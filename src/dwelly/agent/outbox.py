"""`Outbox`: the one safe way to send an email (D20), for the model's tool and for code alike.

`send` writes `send_started` before the POST and `sent` (or `send_failed`) after; what a crash
leaves open is settled by `Store.reconcile_sends` at the start of the next run. There are no guards
and no budget here: `Toolbox` checks the model's email and counts it before it calls `send`; staff
text (`StaffDecisions`) and the emergency acknowledgement (`EmergencyAcks`) are sent as they are.
"""

import logging
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import ValidationError

from dwelly.agent.prompt import strip_quoted
from dwelly.core.log import event, shorten
from dwelly.mail.api import ApiError, MailboxApi
from dwelly.mail.wire import Message, SendMessage
from dwelly.store.records import CaseMail, Party
from dwelly.store.store import Store

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SendResult:
    """How a send ended, with a text for the model or the log.

    `sent`: it went out and is recorded. `rejected`: nothing went out (invalid request, or the API
    refused it with a 4xx). `unknown`: it may have gone out; the next run's reconciliation finds out.
    """

    outcome: Literal["sent", "rejected", "unknown"]
    text: str

    @property
    def sent(self) -> bool:
        return self.outcome == "sent"


class Outbox:
    """Sends one email for a case and records it (D20)."""

    def __init__(self, store: Store, api: MailboxApi) -> None:
        self.store = store
        self.api = api

    async def send(
        self,
        case_id: int,
        to: Party,
        text: str,
        *,
        in_reply_to: str | None = None,
        subject: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> SendResult:
        """`send_started` → POST → `sent` (the message linked, `to` added as a party).

        `to.role` / `to.name` are kept with the send so a reconciled send adds a complete party.
        `extra` is stored in `send_started` too: why the system sent it (`purpose`, `decision_seq`).
        """
        try:
            request = SendMessage(
                to=[to.email], text=text, subject=subject, in_reply_to=in_reply_to
            )
        except ValidationError:
            logger.warning("outbox: invalid request to %r, not sent", to.email)
            return SendResult(
                "rejected",
                f"Refused: {to.email!r} is not a valid email address, or the text is empty or too long.",
            )
        thread_id = await self.store.thread_of(in_reply_to) if in_reply_to else None
        send_seq = await self.store.begin_send(
            case_id,
            to.email,
            thread_id,
            subject,
            text,
            role=to.role,
            name=to.name,
            extra=extra,
        )
        try:
            message = await self.api.send(request)
        except ApiError as error:
            return await self.handle_send_error(case_id, send_seq, error)
        await self.store.record_sent(case_id, message, to, send_seq)
        logger.info(
            '→ %s "%s"',
            to.name or to.email,
            shorten(message.subject, 40),
            extra=event("sent", case=case_id, body=strip_quoted(message.text)),
        )
        return SendResult(
            "sent",
            f"Sent message {message.id} to {to.email} in thread {message.thread_id}.",
        )

    async def handle_send_error(
        self, case_id: int, send_seq: int, error: ApiError
    ) -> SendResult:
        """A failed POST: a 4xx means nothing was sent (`send_failed`); anything else is left open."""
        logger.warning("outbox: send failed: %s", error)
        if error.status is not None and 400 <= error.status < 500:
            await self.store.fail_send(case_id, send_seq, str(error))
            return SendResult("rejected", f"The email was not sent: {error}.")
        return SendResult(
            "unknown",
            f"The email may or may not have been sent: {error}. Do not send it again; "
            "the next run will find out. Use wait_for or hand_over.",
        )


def inbound_mail(mail: list[CaseMail], sender: str | None = None) -> list[Message]:
    """The case's inbound messages, oldest first; only those from `sender` when given. Pure.

    The thread to answer in: the latest from a party (staff text), the first of the case
    (the emergency acknowledgement).
    """
    return [
        m.message
        for m in mail
        if m.message.direction == "inbound"
        and (sender is None or m.message.from_.email.lower() == sender.lower())
    ]
