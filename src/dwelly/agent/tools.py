"""The case agent's tool argument models (their JSON schemas), the `TOOLS` list and `ToolResult`."""

from dataclasses import dataclass
from typing import Annotated

from pydantic import BaseModel, Field


class FindContact(BaseModel):
    """Look up who an email address belongs to."""

    email: Annotated[str, Field(description="The email address to look up.")]


class ListContractors(BaseModel):
    """List the contractors of a trade."""

    trade: Annotated[
        str, Field(description='A trade, for example "locks" or "plumbing".')
    ]


class LandlordOf(BaseModel):
    """Find the landlord of a property and the spending limit agreed with them."""

    property_id: Annotated[
        str, Field(description="The property id, for example prop_31_orchard_2.")
    ]


class SendEmail(BaseModel):
    """Send an email."""

    to: Annotated[str, Field(description="One recipient address.")]
    text: Annotated[str, Field(description="The email body, plain text.")]
    in_reply_to: Annotated[
        str | None,
        Field(
            description=(
                "The id of an email you reply to, the value of the id attribute of an <email> tag, "
                "never a thread id; keeps the thread. Null for a new thread."
            )
        ),
    ] = None
    subject: Annotated[
        str | None,
        Field(description="Subject; required for a new thread, optional for a reply."),
    ] = None


class AuthoriseWork(BaseModel):
    """Tell a contractor to do the work (or book the visit for it), by email."""

    contractor: Annotated[str, Field(description="The contractor's email address.")]
    text: Annotated[
        str,
        Field(description="The email body: the go-ahead, with the time and access."),
    ]
    in_reply_to: Annotated[
        str | None,
        Field(
            description=(
                "The id of the contractor's email you reply to (the id attribute of an <email> tag); "
                "null for a new thread."
            )
        ),
    ] = None
    subject: Annotated[
        str | None,
        Field(description="Subject; required for a new thread, optional for a reply."),
    ] = None


class RecordQuote(BaseModel):
    """Record a contractor's price, from the contractor's own email."""

    message_id: Annotated[
        str, Field(description="Id of the contractor's email with the price.")
    ]
    contractor: Annotated[str, Field(description="The contractor's email address.")]
    amount: Annotated[float, Field(description="The quoted price in pounds.")]


class RecordApproval(BaseModel):
    """Record the landlord's written approval of a spend, from the landlord's own email."""

    message_id: Annotated[
        str, Field(description="Id of the landlord's email that approves.")
    ]
    amount: Annotated[
        float, Field(description="The amount in pounds the landlord approved.")
    ]


class WaitFor(BaseModel):
    """End the run while waiting for someone."""

    party: Annotated[
        str, Field(description="Who the agency is waiting for (email address).")
    ]
    what: Annotated[
        str, Field(description="What is awaited, for example a reply or an approval.")
    ]
    summary: Annotated[
        str,
        Field(description="Two or three sentences: the case so far, for navigation."),
    ]


class HandOver(BaseModel):
    """End the run and give the case to a person at the agency."""

    reason: Annotated[
        str, Field(description="Why a person is needed, in one sentence.")
    ]
    question: Annotated[
        str, Field(description="The decision or question for the person.")
    ]
    summary: Annotated[
        str,
        Field(description="Two or three sentences: the case so far, for navigation."),
    ]


class Close(BaseModel):
    """End the run and close the case: nobody is waiting on the agency."""

    summary: Annotated[
        str, Field(description="Two or three sentences: how the case ended.")
    ]


# name, arguments model, description: the order the model sees them in
TOOLS: tuple[tuple[str, type[BaseModel], str], ...] = (
    (
        "find_contact",
        FindContact,
        "Look up the role and properties of an email address.",
    ),
    (
        "list_contractors",
        ListContractors,
        "List the contractors who do a trade, with their addresses.",
    ),
    (
        "landlord_of",
        LandlordOf,
        "Find a property's landlord and the spending limit per request.",
    ),
    (
        "send_email",
        SendEmail,
        (
            "Send one email. Not for a go-ahead to a contractor (use authorise_work). "
            "Refused if a hard rule would be broken."
        ),
    ),
    (
        "authorise_work",
        AuthoriseWork,
        (
            "The only way to give a contractor the go-ahead (do the work, or book the visit for "
            "it): sends the email. Refused unless the contractor's recorded quote is within the "
            "property's limit or covered by a recorded approval, or the case is an emergency the "
            "operator told you to send a contractor to."
        ),
    ),
    ("record_quote", RecordQuote, "Record a contractor's quote from their email."),
    (
        "record_approval",
        RecordApproval,
        "Record the landlord's approval from their email.",
    ),
    ("wait_for", WaitFor, "End the run: the agency now waits for a named person."),
    ("hand_over", HandOver, "End the run: a person at the agency must decide."),
    ("close", Close, "End the run and close the case."),
)


@dataclass(frozen=True)
class ToolResult:
    """What a tool answers the model; `terminal` ends the run, `ok` False means refused or failed."""

    text: str
    ok: bool = True
    terminal: bool = False
