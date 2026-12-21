from datetime import UTC, datetime
from pathlib import Path

from pydantic import TypeAdapter

from .models import (
    Address,
    Contact,
    Headers,
    Inbound,
    Message,
    MessageList,
    Outbound,
    Query,
)

AGENCY = "agency@example.com"


class Mailbox:
    def __init__(self) -> None:
        self.now = datetime(2026, 4, 13, 9, 2, tzinfo=UTC)
        self.messages: dict[str, Message] = {}
        self.contacts = TypeAdapter(list[Contact]).validate_json(
            Path(__file__).with_name("contacts.json").read_bytes()
        )

    def append(self, letter: Inbound | Outbound) -> Message:
        parent = (
            self.messages[letter.in_reply_to]
            if letter.in_reply_to is not None
            else None
        )
        index = len(self.messages) + 1
        mid = f"msg_{index}"
        subject = letter.subject
        refs = []
        if parent:
            headers = parent.headers
            refs = [*headers.references, headers.message_id]
            if subject is None:
                subject = parent.subject
                if not subject.lower().startswith("re:"):
                    subject = "Re: " + subject
        if isinstance(letter, Inbound):
            if not subject:
                raise ValueError("subject")
            sender = letter.sender
            to, cc = [AGENCY], []
        else:
            sender = Address(email=AGENCY)
            to, cc = letter.to, letter.cc
        message = Message(
            id=mid,
            thread_id=parent.thread_id if parent else f"thr_{index}",
            direction="inbound" if isinstance(letter, Inbound) else "outbound",
            sender=sender,
            to=[Address(email=x) for x in to],
            cc=[Address(email=x) for x in cc],
            subject=subject or "",
            text=letter.text,
            date=self.now,
            in_reply_to=letter.in_reply_to,
            headers=Headers(
                message_id=f"<{mid}@example.com>",
                references=refs,
                in_reply_to=refs[-1] if refs else None,
            ),
        )
        self.messages[mid] = message
        return message

    def page(self, query: Query) -> MessageList:
        start = int(query.cursor[1:])
        if start > len(self.messages):
            raise ValueError("cursor")
        rows = []
        for i, msg in enumerate(self.messages.values()):
            if i < start or query.direction and msg.direction != query.direction:
                continue
            if query.since and msg.date < query.since:
                continue
            if len(rows) == query.limit:
                return MessageList(messages=rows, cursor=f"p{i}", next_cursor=f"p{i}")
            rows.append(msg)
        return MessageList(
            messages=rows, cursor=f"p{len(self.messages)}", next_cursor=None
        )
