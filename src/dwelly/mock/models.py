"""Independent HTTP contracts for the local Dwelly simulator."""

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PlainSerializer

type Timestamp = Annotated[
    AwareDatetime,
    PlainSerializer(datetime.isoformat, return_type=str, when_used="json"),
]
type Email = Annotated[
    str,
    Field(
        pattern=r"^(?:[A-Za-z0-9_'+\-]+\.)*[A-Za-z0-9_'+\-]*[A-Za-z0-9_+-]@(?:[A-Za-z0-9][A-Za-z0-9\-]*\.)+[A-Za-z]{2,}$"
    ),
]
type Record = dict[str, Any]


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    def wire(self) -> Record:
        return self.model_dump(mode="json", by_alias=True)


class Address(Payload):
    email: Email
    name: str | None = Field(default=None, exclude_if=lambda name: name is None)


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


class Headers(Payload):
    message_id: str
    references: list[str]
    in_reply_to: str | None


class Message(Payload):
    model_config = ConfigDict(populate_by_name=True)
    id: str
    thread_id: str
    direction: Literal["inbound", "outbound"]
    sender: Address = Field(alias="from")
    to: list[Address]
    cc: list[Address]
    subject: str
    text: str
    date: Timestamp
    in_reply_to: str | None
    headers: Headers


class MessageList(Payload):
    messages: list[Message]
    cursor: str
    next_cursor: str | None


class ApprovalLimit(Payload):
    amount: int | float
    currency: str


class Property(Payload):
    id: str
    address: str
    approval_limit: ApprovalLimit


class Contact(Payload):
    email: Email
    name: str
    role: Literal["tenant", "landlord", "contractor"]
    phone: str | None
    properties: list[Property]
    trades: list[str]


class Subscribe(BaseModel):
    url: str


class Subscription(Payload):
    id: str
    url: str
    secret: str = Field(repr=False)
    created_at: Timestamp


class WebhookPayload(Payload):
    id: str
    created_at: Timestamp
    type: Literal["ping", "message.received"]
    data: dict[str, str]


class ChatCompletionRequest(BaseModel):
    # The proxy accepts provider options such as tools and response_format.
    model_config = ConfigDict(extra="allow")
    model: str
    messages: list[Record] = Field(min_length=1)
