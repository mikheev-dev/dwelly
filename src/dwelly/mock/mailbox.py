import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

type Email = Annotated[
    str,
    Field(
        pattern=r"^(?:[A-Za-z0-9_'+\-]+\.)*[A-Za-z0-9_'+\-]*[A-Za-z0-9_+-]@(?:[A-Za-z0-9][A-Za-z0-9\-]*\.)+[A-Za-z]{2,}$"
    ),
]
type Record = dict[str, Any]
AGENCY = "agency@example.com"


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Address(Payload):
    email: Email
    name: str | None = None


class Letter(Payload):
    subject: str | None = Field(default=None, max_length=300)
    text: str = Field(min_length=1, max_length=20000)
    in_reply_to: str | None = None


class Inbound(Letter):
    sender: Address = Field(alias="from")
    delivery: Literal["normal", "duplicate", "hold", "omit"] = "normal"


class Outbound(Letter):
    to: list[Email] = Field(min_length=1, max_length=10)
    cc: list[Email] = Field(default_factory=list, max_length=10)


class Query(Payload):
    limit: int = Field(default=50, ge=1, le=100)
    direction: Literal["inbound", "outbound"] | None = None
    since: AwareDatetime | None = None
    cursor: str = Field(default="p0", pattern=r"^p[0-9]{1,10}$")


class Advance(Payload):
    seconds: int = Field(gt=0, strict=True)


class Mailbox:
    def __init__(self) -> None:
        self.now = datetime(2026, 4, 13, 9, 2, tzinfo=UTC)
        self.messages: dict[str, Record] = {}
        self.contacts: list[Record] = json.loads(
            Path(__file__).with_name("contacts.json").read_text()
        )

    def append(self, letter: Inbound | Outbound) -> Record:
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
            headers = parent["headers"]
            refs = [*headers["references"], headers["message_id"]]
            if subject is None:
                subject = parent["subject"]
                if not subject.lower().startswith("re:"):
                    subject = "Re: " + subject
        if isinstance(letter, Inbound):
            if not subject:
                raise ValueError("subject")
            sender = letter.sender.model_dump(exclude_none=True)
            to, cc = [AGENCY], []
        else:
            sender = {"email": AGENCY}
            to, cc = letter.to, letter.cc
        message = {
            "id": mid,
            "thread_id": parent["thread_id"] if parent else f"thr_{index}",
            "direction": "inbound" if isinstance(letter, Inbound) else "outbound",
            "from": sender,
            "to": [{"email": x} for x in to],
            "cc": [{"email": x} for x in cc],
            "subject": subject or "",
            "text": letter.text,
            "date": self.now.isoformat(),
            "in_reply_to": letter.in_reply_to,
            "headers": {
                "message_id": f"<{mid}@example.com>",
                "references": refs,
                "in_reply_to": refs[-1] if refs else None,
            },
        }
        self.messages[mid] = message
        return message

    def page(self, query: Query) -> Record:
        start = int(query.cursor[1:])
        if start > len(self.messages):
            raise ValueError("cursor")
        rows = []
        for i, msg in enumerate(self.messages.values()):
            if i < start or query.direction and msg["direction"] != query.direction:
                continue
            if query.since and datetime.fromisoformat(msg["date"]) < query.since:
                continue
            if len(rows) == query.limit:
                return {"messages": rows, "cursor": f"p{i}", "next_cursor": f"p{i}"}
            rows.append(msg)
        return {
            "messages": rows,
            "cursor": f"p{len(self.messages)}",
            "next_cursor": None,
        }
