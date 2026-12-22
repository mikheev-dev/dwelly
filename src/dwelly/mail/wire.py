"""Wire models for the mailbox API, shaped exactly as `openapi.json` components.

Shared by the agent's client (`api`), the store (messages are kept as these) and the mock server.
"""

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
    """Base of all wire models: unknown fields are kept, so a spec addition is not lost."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)


class Address(WireModel):
    """An email address with an optional display name."""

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
    """RFC 5322 threading headers of a message."""

    message_id: str
    in_reply_to: str | None
    references: list[str]


class Message(WireModel):
    """An email, inbound or outbound (spec `Message`); `from_` is the `from` field."""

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
    """One page of `GET /messages`: `next_cursor` is None on the last page, `cursor` is for the next poll."""

    messages: list[Message]
    next_cursor: str | None
    cursor: str


class SendMessage(WireModel):
    """Request body of `POST /messages`; the limits are the spec's."""

    to: list[Email] = Field(min_length=1, max_length=10)
    cc: list[Email] = Field(default_factory=list, max_length=10)
    subject: str | None = Field(default=None, max_length=300)
    text: str = Field(min_length=1, max_length=20000)
    in_reply_to: str | None = None


class ApprovalLimit(WireModel):
    """The most a landlord lets the agency spend on a property without asking."""

    amount: float
    currency: str


class Property(WireModel):
    """A property a contact is linked to, with its spending limit."""

    id: str
    address: str
    approval_limit: ApprovalLimit


class Contact(WireModel):
    """A known person: tenant, landlord or contractor (spec `Contact`)."""

    email: str
    name: str
    role: Role
    phone: str | None
    properties: list[Property]
    trades: list[str]


class ContactList(WireModel):
    """Response of `GET /contacts`."""

    contacts: list[Contact]


class ErrorDetail(WireModel):
    """The `code` and human `message` of an API error."""

    code: str
    message: str


class ErrorResponse(WireModel):
    """Body of every API error: `{"error": {...}}`."""

    error: ErrorDetail


class WebhookData(WireModel):
    """The ids in a `message.received` event; empty for `ping`."""

    message_id: str | None = None
    thread_id: str | None = None


class WebhookPayload(WireModel):
    """The JSON body of a webhook delivery (spec `WebhookPayload`)."""

    id: str
    type: str  # `message.received` or `ping`; other types are accepted and ignored
    created_at: str
    data: WebhookData


class Subscribe(WireModel):
    """Body of `POST /subscriptions`."""

    url: str


class Subscription(WireModel):
    """A registered webhook URL and the secret that signs its deliveries."""

    id: str
    url: str
    secret: str
    created_at: str


class PingResult(WireModel):
    """What happened to the `ping` sent at registration."""

    delivered: bool
    http_status: float | None
    error: str | None


class Subscribed(WireModel):
    """Response of `POST /subscriptions`: the subscription and the ping's result."""

    subscription: Subscription
    ping: PingResult


class CurrentSubscription(WireModel):
    """Response of `GET /subscriptions`; `subscription` is None when none is registered."""

    subscription: Subscription | None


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
