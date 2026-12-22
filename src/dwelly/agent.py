"""The case agent's tools: `Toolbox`, bound to one case and one run.

The model chooses the steps; the tools enforce the agency's hard rules in code (`guards`) and
every refusal comes back to the model as text. The tool loop (`CaseAgent`) is a later phase and
uses `Toolbox.schemas()` for the model call and `Toolbox.dispatch()` for each tool call. The
schemas need no instance, so the next-action eval can show them to a model without executing.
Sending is safe against a crash (D20): `send_started` is written before the POST, `sent` or
`send_failed` after, and `Store.reconcile_sends` settles what a crash left open.
"""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Any

from openai import pydantic_function_tool
from openai.types.chat import ParsedFunctionToolCall
from pydantic import BaseModel, Field, ValidationError

from dwelly.api import ApiError, MailboxApi
from dwelly.case_prompt import strip_quoted
from dwelly.guards import Guards, format_amount
from dwelly.log import log_context
from dwelly.store import Party, Store
from dwelly.wire import Contact, SendMessage, parse_time

logger = logging.getLogger(__name__)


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
            description="Id of the message you reply to (keeps the thread); null for a new thread."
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
        "Send one email. Refused if a hard rule would be broken.",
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


class Toolbox:
    """The tools of one case agent run, with their guards.

    Built per run: it keeps the number of emails sent and the contacts looked up in this run.
    `dispatch` runs a model's tool call; `run` runs one parsed argument model.
    """

    # tools with an outside effect (D11): the loop checks for news before running them
    EFFECT_TOOLS = frozenset({"send_email"})

    def __init__(
        self,
        case_id: int,
        run_id: str,
        store: Store,
        api: MailboxApi,
        guards: Guards | None = None,
    ) -> None:
        self.case_id = case_id
        self.run_id = run_id
        self.store = store
        self.api = api
        self.guards = guards or Guards()
        self.sent = 0
        self.send_unknown = (
            False  # a POST failed ambiguously: nothing more is sent in this run
        )
        self.looked_up: set[str] = set()
        self.contact_cache: dict[str, Contact | None] = {}
        self.book: list[Contact] | None = None
        self.handlers: dict[type[BaseModel], Callable[[Any], Awaitable[ToolResult]]] = {
            FindContact: self.find_contact,
            ListContractors: self.list_contractors,
            LandlordOf: self.landlord_of,
            SendEmail: self.send_email,
            RecordQuote: self.record_quote,
            RecordApproval: self.record_approval,
            WaitFor: self.wait_for,
            HandOver: self.hand_over,
            Close: self.close,
        }

    @staticmethod
    def schemas() -> list[Any]:
        """The tool definitions for `ModelClient.tools`; no instance and no execution needed."""
        return [
            pydantic_function_tool(model, name=name, description=description)
            for name, model, description in TOOLS
        ]

    @property
    def sends_exhausted(self) -> bool:
        """True once this run may send no more: budget used, or a send's outcome is unknown (the loop ends the run)."""
        return self.send_unknown or self.guards.check_send_budget(self.sent) is not None

    async def dispatch(self, call: ParsedFunctionToolCall) -> ToolResult:
        """Run a tool call from the model; bad names or arguments come back as a failed result."""
        arguments = call.function.parsed_arguments
        if arguments is None or type(arguments) not in self.handlers:
            logger.warning(
                "toolbox: unknown tool or bad arguments: %s", call.function.name
            )
            return ToolResult(
                f"Unknown tool or invalid arguments: {call.function.name}.", ok=False
            )
        return await self.run(arguments)

    async def run(self, arguments: BaseModel) -> ToolResult:
        """Run one tool from its parsed arguments; a mailbox API failure is a failed result."""
        handler = self.handlers[type(arguments)]
        with log_context(case_id=str(self.case_id), run_id=self.run_id):
            try:
                return await handler(arguments)
            except ApiError as error:
                logger.warning(
                    "toolbox: %s failed: %s", type(arguments).__name__, error
                )
                return ToolResult(f"The mailbox API failed: {error}.", ok=False)

    def refuse(self, tool: str, text: str) -> ToolResult:
        """A guard said no: log it and tell the model."""
        logger.warning("toolbox: guard refused %s: %s", tool, text)
        return ToolResult(text, ok=False)

    # --- lookups ------------------------------------------------------------------------------

    async def contact_for(self, email: str) -> Contact | None:
        """The contact record of an address (the contacts API, never a signature); None when unknown."""
        key = email.lower()
        if key not in self.contact_cache:
            found = await self.api.contacts(email=email)
            self.contact_cache[key] = found[0] if found else None
        return self.contact_cache[key]

    async def directory(self) -> list[Contact]:
        """Every known contact, fetched once per run."""
        if self.book is None:
            people: list[Contact] = []
            for role in ("tenant", "landlord", "contractor"):
                people += await self.api.contacts(role=role)
            self.book = people
        return self.book

    async def property_limit(self, property_id: str | None) -> float | None:
        """The spending limit agreed for a property, None when unknown."""
        if property_id is None:
            return None
        for person in await self.directory():
            for prop in person.properties:
                if prop.id == property_id:
                    return prop.approval_limit.amount
        return None

    async def find_contact(self, args: FindContact) -> ToolResult:
        contact = await self.contact_for(args.email)
        if contact is None:
            return ToolResult(
                f"No contact record for {args.email}: the sender is unverified."
            )
        self.looked_up.add(contact.email.lower())
        return ToolResult(describe(contact))

    async def list_contractors(self, args: ListContractors) -> ToolResult:
        trade = args.trade.lower()
        found = [
            c
            for c in await self.api.contacts(role="contractor")
            if any(trade in t.lower() for t in c.trades)
        ]
        self.looked_up.update(c.email.lower() for c in found)
        if not found:
            return ToolResult(f"No contractor found for the trade {args.trade!r}.")
        return ToolResult("\n".join(describe(c) for c in found))

    async def landlord_of(self, args: LandlordOf) -> ToolResult:
        landlords = [
            c
            for c in await self.api.contacts(role="landlord")
            if any(p.id == args.property_id for p in c.properties)
        ]
        self.looked_up.update(c.email.lower() for c in landlords)
        if not landlords:
            return ToolResult(f"No landlord found for {args.property_id}.")
        return ToolResult("\n".join(describe(c, args.property_id) for c in landlords))

    # --- send_email -----------------------------------------------------------------------------

    async def send_email(self, args: SendEmail) -> ToolResult:
        """Check the guards, write `send_started`, POST, then `sent` (D20) and link the message."""
        refusal = await self.send_refusal(args)
        if refusal is not None:
            return self.refuse("send_email", refusal)
        try:
            request = SendMessage(
                to=[args.to],
                text=args.text,
                subject=args.subject,
                in_reply_to=args.in_reply_to,
            )
        except ValidationError:
            return self.refuse(
                "send_email",
                f"Refused: {args.to!r} is not a valid email address, or the text is empty or too long.",
            )
        thread_id = (
            await self.store.thread_of(args.in_reply_to) if args.in_reply_to else None
        )
        contact = await self.contact_for(args.to)
        send_seq = await self.store.begin_send(
            self.case_id,
            args.to,
            thread_id,
            args.subject,
            args.text,
            role=contact.role if contact else None,
            name=contact.name if contact else None,
        )
        try:
            message = await self.api.send(request)
        except ApiError as error:
            return await self.send_error(send_seq, error)
        self.sent += 1
        party = Party(
            args.to,
            contact.role if contact else None,
            contact.name if contact else None,
        )
        await self.store.record_sent(self.case_id, message, party, send_seq)
        logger.info(
            "toolbox: sent %s to %s in %s", message.id, args.to, message.thread_id
        )
        return ToolResult(
            f"Sent message {message.id} to {args.to} in thread {message.thread_id}."
        )

    async def send_error(self, send_seq: int, error: ApiError) -> ToolResult:
        """A failed POST: a 4xx means nothing was sent; anything else is left for `reconcile_sends`."""
        logger.warning("toolbox: send_email failed: %s", error)
        if error.status is not None and 400 <= error.status < 500:
            await self.store.fail_send(self.case_id, send_seq, str(error))
            return ToolResult(f"The email was not sent: {error}.", ok=False)
        self.send_unknown = True
        self.sent += 1  # it may have gone out, so it counts against the budget
        return ToolResult(
            f"The email may or may not have been sent: {error}. Do not send it again; "
            "the next run will find out. Use wait_for or hand_over.",
            ok=False,
        )

    async def send_refusal(self, args: SendEmail) -> str | None:
        """The first guard that says no to this send, or None."""
        guards = self.guards
        case = await self.store.case(self.case_id)
        assert case is not None, f"case {self.case_id} vanished"
        parties = [p.email for p in case.parties]
        if self.send_unknown:
            return (
                "Refused: send outcome unknown: the previous send in this run may or may not have gone out, so nothing "
                "more is sent now. Use wait_for or hand_over."
            )
        refusal = guards.check_send_budget(self.sent) or guards.check_recipient(
            args.to, parties, self.looked_up
        )
        if refusal:
            return refusal
        if args.in_reply_to is None and not args.subject:
            return "Refused: a new thread needs a subject (or reply with in_reply_to)."
        thread = None
        if args.in_reply_to is not None:
            thread = await self.store.thread_emails(args.in_reply_to)
        recipient = await self.contact_for(args.to)
        quote_amount, approved = await self.spend_of(args.to)
        shown = (
            f"{args.subject or ''}\n{args.text}"  # the subject is checked like the text
        )
        return (
            guards.check_reply_thread(args.in_reply_to, args.to, thread)
            or guards.check_payment_change(shown)
            or guards.check_private_data(
                shown,
                recipient,
                await self.directory(),
                parties,
                case.property_id,
                self.looked_up,
            )
            or guards.check_contractor_go_ahead(
                args.text,
                recipient,
                quote_amount,
                await self.property_limit(case.property_id),
                approved,
            )
        )

    async def spend_of(self, contractor: str) -> tuple[float | None, float | None]:
        """The contractor's latest recorded quote and the largest approval recorded after it."""
        quotes = [
            q
            for q in await self.store.case_quotes(self.case_id)
            if q.contractor.lower() == contractor.lower()
        ]
        if not quotes:
            return None, None
        latest = quotes[-1]
        later = [
            a.amount
            for a in await self.store.case_approvals(self.case_id)
            if a.seq > latest.seq
        ]
        return latest.amount, max(later, default=None)

    # --- quotes and approvals -------------------------------------------------------------------

    async def record_quote(self, args: RecordQuote) -> ToolResult:
        if args.amount <= 0:
            return self.refuse(
                "record_quote",
                "Refused: the amount must be a positive number of pounds.",
            )
        message = await self.store.case_message(self.case_id, args.message_id)
        if message is None:
            return self.refuse(
                "record_quote",
                f"Refused: message {args.message_id} is not part of this case.",
            )
        sender = await self.contact_for(message.from_.email)
        new_text = strip_quoted(message.text)
        refusal = (
            self.guards.check_quote_source(
                sender, args.contractor, message.direction == "inbound"
            )
            or self.guards.check_quote_amount(args.amount, new_text)
            or self.guards.check_payment_change(new_text)
        )
        if refusal:
            return self.refuse("record_quote", refusal)
        await self.store.record_quote(
            self.case_id, message.id, args.contractor, args.amount
        )
        return ToolResult(
            f"Recorded the quote of £{format_amount(args.amount)} from {args.contractor}."
        )

    async def record_approval(self, args: RecordApproval) -> ToolResult:
        message = await self.store.case_message(self.case_id, args.message_id)
        if message is None:
            return self.refuse(
                "record_approval",
                f"Refused: message {args.message_id} is not part of this case.",
            )
        case = await self.store.case(self.case_id)
        assert case is not None, f"case {self.case_id} vanished"
        quotes = await self.store.case_quotes(self.case_id)
        quote_mail = (
            await self.store.case_message(self.case_id, quotes[-1].message_id)
            if quotes
            else None
        )
        sender = await self.contact_for(message.from_.email)
        # An approval must cover the latest quote of ANY contractor (stricter than guard 4, which
        # looks at the quote of the contractor being written to): see `spend_of`.
        refusal = self.guards.check_approval(
            sender,
            message.direction == "inbound",
            case.property_id,
            args.amount,
            quotes[-1].amount if quotes else None,
            parse_time(message.date),
            parse_time(quote_mail.date) if quote_mail else None,
        ) or self.guards.check_payment_change(strip_quoted(message.text))
        if refusal:
            return self.refuse("record_approval", refusal)
        assert sender is not None  # check_approval refuses an unknown sender
        await self.store.record_approval(
            self.case_id, message.id, sender.email, args.amount
        )
        return ToolResult(
            f"Recorded the approval of £{format_amount(args.amount)} from {sender.name}."
        )

    # --- terminal tools -------------------------------------------------------------------------

    async def wait_for(self, args: WaitFor) -> ToolResult:
        waiting = f"{args.party}: {args.what}"
        done = await self.store.end_run(
            self.case_id, "waiting", args.summary, waiting, "wait", waiting
        )
        return self.ended(done, f"Waiting for {waiting}.")

    async def hand_over(self, args: HandOver) -> ToolResult:
        done = await self.store.end_run(
            self.case_id,
            "needs_operator",
            args.summary,
            args.reason,
            "handover",
            args.reason,
            {"question": args.question},
        )
        return self.ended(done, "Handed over to the operator.")

    async def close(self, args: Close) -> ToolResult:
        done = await self.store.end_run(
            self.case_id, "closed", args.summary, None, "close", args.summary
        )
        return self.ended(done, "Case closed.")

    def ended(self, done: bool, text: str) -> ToolResult:
        """The result of a terminal tool; the run ends either way."""
        if done:
            return ToolResult(text, terminal=True)
        logger.warning(
            "toolbox: the operator has taken case %s; nothing changed", self.case_id
        )
        return ToolResult(
            "The operator has taken over this case; nothing was changed. Stop now.",
            ok=False,
            terminal=True,
        )


def describe(contact: Contact, property_id: str | None = None) -> str:
    """One contact as text for the model (no phone number: the model never needs to quote it)."""
    line = f"{contact.name} <{contact.email}>, {contact.role}"
    if contact.trades:
        line += f", trades: {', '.join(contact.trades)}"
    for prop in contact.properties:
        if property_id is None or prop.id == property_id:
            limit = format_amount(prop.approval_limit.amount)
            line += f"; property {prop.id} ({prop.address}), limit £{limit} per request"
    return line
