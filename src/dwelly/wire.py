"""Wire models for the mailbox API, shaped exactly as `openapi.json` components."""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StringConstraints,
    model_serializer,
)

Role = Literal["tenant", "landlord", "contractor"]
Direction = Literal["inbound", "outbound"]

EMAIL_PATTERN = (
    r"^(?:[A-Za-z0-9_'+\-]+\.)*[A-Za-z0-9_'+\-]*[A-Za-z0-9_+-]@"
    r"(?:[A-Za-z0-9][A-Za-z0-9\-]*\.)+[A-Za-z]{2,}$"
)
Email = Annotated[str, StringConstraints(pattern=EMAIL_PATTERN)]


class WireModel(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)


class Address(WireModel):
    email: str
    name: str | None = None

    @model_serializer(mode="wrap")
    def omit_missing_name(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        """The spec's `name` is an optional string, not nullable: leave it out when unknown."""
        data = handler(self)
        if data.get("name") is None:
            data.pop("name", None)
        return data


class MessageHeaders(WireModel):
    message_id: str
    in_reply_to: str | None
    references: list[str]


class Message(WireModel):
    id: str
    thread_id: str
    direction: Direction
    from_: Address = Field(alias="from")
    to: list[Address]
    cc: list[Address]
    subject: str
    text: str
    date: str
    in_reply_to: str | None
    headers: MessageHeaders


class MessageList(WireModel):
    messages: list[Message]
    next_cursor: str | None
    cursor: str


class SendMessage(WireModel):
    to: list[Email] = Field(min_length=1, max_length=10)
    cc: list[Email] = Field(default_factory=list, max_length=10)
    subject: str | None = Field(default=None, max_length=300)
    text: str = Field(min_length=1, max_length=20000)
    in_reply_to: str | None = None


class ApprovalLimit(WireModel):
    amount: float
    currency: str


class Property(WireModel):
    id: str
    address: str
    approval_limit: ApprovalLimit


class Contact(WireModel):
    email: str
    name: str
    role: Role
    phone: str | None
    properties: list[Property]
    trades: list[str]


class ContactList(WireModel):
    contacts: list[Contact]


class ErrorDetail(WireModel):
    code: str
    message: str


class ErrorResponse(WireModel):
    error: ErrorDetail


def format_time(moment: datetime) -> str:
    """ISO 8601 UTC with milliseconds and a trailing Z."""
    return (
        moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.")
        + f"{moment.microsecond // 1000:03d}Z"
    )


def parse_time(text: str) -> datetime:
    """Parse ISO 8601 (Z or offset) into an aware UTC datetime; naive input is taken as UTC."""
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)
