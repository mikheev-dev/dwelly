"""Mailbox records received from Dwelly."""

from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field

from dwelly.domain.models import Record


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
