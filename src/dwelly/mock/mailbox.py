"""In-memory mailbox logic of the mock server. No I/O except loading the scenario (in a thread)."""

import asyncio
import json
import re
import secrets
import string
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from dwelly.mail.wire import (
    Address,
    Contact,
    Message,
    MessageHeaders,
    MessageList,
    SendMessage,
    format_time,
    parse_time,
)
from dwelly.mock.cast import Cast

DEFAULT_SCENARIO = Path(__file__).parent / "scenario.json"
CURSOR_PATTERN = re.compile(r"cur_([a-z0-9]+)_(\d+)")
TOKEN_ALPHABET = string.ascii_lowercase + string.digits
REPLY_PREFIX = re.compile(r"re:", re.IGNORECASE)
MAX_LIMIT = 100


class Scenario(Cast):
    """`scenario.json`: the agency's own address, the contact book, and the rehearsal `Cast`."""

    agency: Address
    contacts: list[Contact]


async def load_scenario(path: Path | None = None) -> Scenario:
    """Read and validate the scenario file (default: the one next to this module)."""
    text = await asyncio.to_thread((path or DEFAULT_SCENARIO).read_text)
    return Scenario.model_validate(json.loads(text))


class SimClock:
    """Simulated time: real elapsed seconds times `factor`, plus manual advances."""

    def __init__(
        self,
        start: datetime,
        factor: float,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.start = start
        self.factor = factor
        self.monotonic = monotonic
        self.origin = monotonic()
        self.advanced = timedelta()

    def now(self) -> datetime:
        """The current simulated time (timezone-aware)."""
        elapsed = (self.monotonic() - self.origin) * self.factor
        return self.start + timedelta(seconds=elapsed) + self.advanced

    def advance(self, minutes: float) -> None:
        """Jump forward by `minutes` of simulated time; `ValueError` unless positive."""
        if minutes <= 0:
            raise ValueError("minutes must be positive")
        self.advanced += timedelta(minutes=minutes)


class MailboxError(Exception):
    """A failure with the spec's HTTP `status` and error `code`; the server turns it into an error body."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class MockMailbox:
    """The mock's in-memory mailbox: messages, threads, cursors and the contact book.

    Behaves like the real API as `openapi.json` describes it. Used by `MockServer`; tests drive
    it directly. Message ids and cursors carry `run_token`, so ones from an earlier mock run
    are rejected (that is what makes the agent's cursor "resync" path testable).
    """

    def __init__(
        self,
        agency: Address,
        contacts: list[Contact],
        clock: SimClock,
        run_token: str | None = None,
    ) -> None:
        # Ids and cursors carry the token, so ones from an earlier mock run never match.
        self.run_token = run_token or "".join(
            secrets.choice(TOKEN_ALPHABET) for _ in range(6)
        )
        self.agency = agency
        self.contacts_list = contacts
        self.clock = clock
        self.messages: list[Message] = []
        self.by_id: dict[str, Message] = {}
        self.thread_count = 0
        # Called with each inbound message once stored; the server hooks webhooks in here.
        self.on_inbound: Callable[[Message], None] | None = None

    # Public methods are async (the mock's service API, D16); the core below is plain in-memory code.

    async def send(self, req: SendMessage) -> Message:
        """Store an outbound message from the agency; `MailboxError` 404 if `in_reply_to` is unknown."""
        return self._append(
            direction="outbound",
            sender=self.agency,
            to=[self._address(email) for email in req.to],
            cc=[self._address(email) for email in req.cc],
            subject=req.subject,
            text=req.text,
            in_reply_to=req.in_reply_to,
        )

    async def receive(
        self,
        sender: Address,
        subject: str | None,
        text: str,
        in_reply_to: str | None = None,
        to: list[Address] | None = None,
    ) -> Message:
        """Store an inbound message (a person writing to the agency); a missing name is looked up in the contacts."""
        return self._append(
            direction="inbound",
            sender=self._address(sender.email, sender.name),
            to=[self._address(a.email, a.name) for a in to]
            if to is not None
            else [self.agency],
            cc=[],
            subject=subject,
            text=text,
            in_reply_to=in_reply_to,
        )

    async def get(self, message_id: str) -> Message:
        """The message, or `MailboxError` 404."""
        return self.find(message_id)

    def find(self, message_id: str) -> Message:
        message = self.by_id.get(message_id)
        if message is None:
            raise MailboxError(404, "not_found", "No message with this id.")
        return message

    async def contacts(self, email: str | None, role: str | None) -> list[Contact]:
        """Filter the contact book (email case-insensitive); 400 unless a filter is given."""
        if email is None and role is None:
            raise MailboxError(
                400, "bad_request", "Give at least one filter: email or role."
            )
        return self.matching_contacts(email, role)

    def matching_contacts(self, email: str | None, role: str | None) -> list[Contact]:
        return [
            contact
            for contact in self.contacts_list
            if (email is None or contact.email.lower() == email.lower())
            and (role is None or contact.role == role)
        ]

    async def page(
        self,
        cursor: str | None,
        since: datetime | None,
        direction: str | None,
        limit: int = 50,
    ) -> MessageList:
        """One page after `cursor`, oldest first, filtered by `since` and `direction`.

        `cursor` is a position in the whole log, not in the filtered list, so a filter does not
        skip messages. `next_cursor` is set when more matches remain. 422 for a bad limit or a
        cursor from another run.
        """
        if not 1 <= limit <= MAX_LIMIT:
            raise MailboxError(
                422, "validation_failed", f"limit must be between 1 and {MAX_LIMIT}."
            )
        start = self._cursor_position(cursor)
        total = len(self.messages)
        matching = [
            position
            for position in range(start + 1, total + 1)
            if self._matches(self.messages[position - 1], since, direction)
        ]
        taken = matching[:limit]
        if len(taken) == limit:
            position = taken[-1]
        else:
            position = max(start, total)
        new_cursor = f"cur_{self.run_token}_{position}"
        return MessageList(
            messages=[self.messages[p - 1] for p in taken],
            next_cursor=new_cursor if len(matching) > limit else None,
            cursor=new_cursor,
        )

    def _cursor_position(self, cursor: str | None) -> int:
        if cursor is None:
            return 0
        match = CURSOR_PATTERN.fullmatch(cursor)
        if (
            match is None
            or match.group(1) != self.run_token
            or int(match.group(2)) > len(self.messages)
        ):
            raise MailboxError(422, "validation_failed", "Invalid cursor.")
        return int(match.group(2))

    @staticmethod
    def _matches(
        message: Message, since: datetime | None, direction: str | None
    ) -> bool:
        return (since is None or parse_time(message.date) >= since) and (
            direction is None or message.direction == direction
        )

    def _address(self, email: str, name: str | None = None) -> Address:
        if name is None:
            known = self.matching_contacts(email, None) if email else []
            name = known[0].name if known else None
        return Address(email=email, name=name)

    def _append(
        self,
        direction: str,
        sender: Address,
        to: list[Address],
        cc: list[Address],
        subject: str | None,
        text: str,
        in_reply_to: str | None,
    ) -> Message:
        """Add a message to the log; a reply joins its parent's thread, anything else starts one."""
        parent = self.find(in_reply_to) if in_reply_to is not None else None
        if parent is None:
            self.thread_count += 1
            thread_id = f"thr_{self.run_token}{self.thread_count}"
            references: list[str] = []
            parent_message_id = None
        else:
            thread_id = parent.thread_id
            references = [*parent.headers.references, parent.headers.message_id]
            parent_message_id = parent.headers.message_id
        if subject is None:
            subject = self._default_subject(parent)
        message_id = f"msg_{self.run_token}{len(self.messages) + 1}"
        message = Message(
            id=message_id,
            thread_id=thread_id,
            direction=direction,
            from_=sender,
            to=to,
            cc=cc,
            subject=subject,
            text=text,
            date=format_time(self.clock.now()),
            in_reply_to=in_reply_to,
            headers=MessageHeaders(
                message_id=f"<{message_id}@northgatelets.example>",
                in_reply_to=parent_message_id,
                references=references,
            ),
        )
        self.messages.append(message)
        self.by_id[message_id] = message
        if direction == "inbound" and self.on_inbound is not None:
            self.on_inbound(message)
        return message

    @staticmethod
    def _default_subject(parent: Message | None) -> str:
        if parent is None:
            return ""
        if REPLY_PREFIX.match(parent.subject):
            return parent.subject
        return f"Re: {parent.subject}"
