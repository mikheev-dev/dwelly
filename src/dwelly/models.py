from datetime import datetime
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

type Record = dict[str, Any]
type Urgency = Literal["emergency", "urgent", "routine"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Address(BaseModel):
    email: str
    name: str | None = None


class Message(BaseModel):
    id: str
    thread_id: str
    direction: Literal["inbound", "outbound"]
    sender: Address = Field(alias="from")
    to: list[Address]
    cc: list[Address]
    subject: str
    text: str
    date: AwareDatetime
    in_reply_to: str | None
    headers: Record


class Entry(BaseModel):
    id: str
    thread: str
    email: str
    text: str
    date: datetime
    action: str = ""
    role: str = ""
    parent: str | None = None


class Case(BaseModel):
    id: int = 0
    revision: int = 0
    topic: str
    property_id: str = ""
    address: str = ""
    limit: str = ""
    history: list[Entry] = Field(default_factory=list)
    urgency: Urgency = "routine"
    deadline: datetime | None = None
    unanswered_since: datetime | None = None
    status: Literal["open", "needs_operator", "closed"] = "open"
    ready: bool = True
    reason: str = ""
    hold: str = ""
    instruction: str = ""
    turns: int = 0

    def latest(self, role: str) -> Entry | None:
        return next(
            (m for m in reversed(self.history) if m.role == role and not m.action), None
        )

    def sent(self, action: str) -> Entry | None:
        return next((m for m in reversed(self.history) if m.action == action), None)

    def pause(self, reason: str) -> None:
        self.status = "needs_operator"
        self.ready = False
        self.reason = reason
        self.hold = f"{self.id}-{self.revision}"
