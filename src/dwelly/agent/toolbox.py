"""The case agent's tools: `Toolbox`, bound to one case and one run.

The model chooses the steps; the tools enforce the agency's content rules in code (`guards`) and
every refusal comes back to the model as text. The tool loop (`CaseAgent`, `agent/loop.py`) uses
`Toolbox.schemas()` for the model call and `Toolbox.dispatch()` for each tool call, after its own
`gate` (news, case taken, triage pending, send budget). The schemas need no instance, so the
next-action eval can show them to a model without executing. Emails go out through `Outbox` (D20).
"""

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from openai import pydantic_function_tool
from openai.types.chat import ParsedFunctionToolCall
from pydantic import BaseModel

from dwelly.agent.guards import Guards, format_amount
from dwelly.agent.outbox import Outbox
from dwelly.agent.prompt import contact_line, strip_quoted
from dwelly.agent.spend import quote_and_approval_for, recorded_quotes
from dwelly.agent.tools import (
    TOOLS,
    Close,
    FindContact,
    HandOver,
    LandlordOf,
    ListContractors,
    RecordApproval,
    RecordQuote,
    SendEmail,
    ToolResult,
    WaitFor,
)
from dwelly.core.log import log_context
from dwelly.mail.api import ApiError, MailboxApi
from dwelly.mail.wire import Contact, parse_time
from dwelly.store.records import Party
from dwelly.store.store import Store

logger = logging.getLogger(__name__)


SEND_UNKNOWN = (
    "Refused: send outcome unknown: the previous send in this run may or may not have gone out, so nothing "
    "more is sent now. Use wait_for or hand_over."
)


class Toolbox:
    """The tools of one case agent run, with their guards.

    Built per run: it keeps the number of emails the model sent and the contacts looked up in this
    run. `dispatch` runs a model's tool call; `run_parsed` runs one parsed argument model.
    """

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
        self.outbox = Outbox(store, api)
        self.sent = 0  # emails the model sent in this run (its budget); staff text does not count
        # a POST failed ambiguously: nothing more is sent in this run
        self.send_unknown = False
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

    def budget_refusal(self) -> str | None:
        """Why the model may send no more in this run (budget used, or a send's outcome is unknown), or None."""
        if self.send_unknown:
            return SEND_UNKNOWN
        return self.guards.check_send_budget(self.sent)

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
        return await self.run_parsed(arguments)

    async def run_parsed(self, arguments: BaseModel) -> ToolResult:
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

    async def all_contacts(self) -> list[Contact]:
        """Every known contact, fetched once per run."""
        if self.book is None:
            people: list[Contact] = []
            for role in ("tenant", "landlord", "contractor"):
                people += await self.api.contacts(role=role)
            self.book = people
        return self.book

    async def approval_limit_of(self, property_id: str | None) -> float | None:
        """The spending limit agreed for a property, None when unknown."""
        if property_id is None:
            return None
        for person in await self.all_contacts():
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
        """Check the guards, then send through `Outbox`; a send that may have gone out counts."""
        refusal = await self.check_send(args)
        if refusal is not None:
            return self.refuse("send_email", refusal)
        contact = await self.contact_for(args.to)
        to = Party(args.to, contact.role, contact.name) if contact else Party(args.to)
        result = await self.outbox.send(
            self.case_id,
            to,
            args.text,
            in_reply_to=args.in_reply_to,
            subject=args.subject,
        )
        if result.outcome == "rejected":
            return ToolResult(result.text, ok=False)  # nothing went out: not counted
        self.sent += 1
        self.send_unknown = result.outcome == "unknown"
        return ToolResult(result.text, ok=result.sent)

    async def check_send(self, args: SendEmail) -> str | None:
        """The first rule that says no to this email, or None: budget, recipient, thread, content, spend."""
        guards = self.guards
        refusal = self.budget_refusal()
        if refusal:
            return refusal
        case = await self.store.case(self.case_id)
        assert case is not None, f"case {self.case_id} vanished"
        parties = [p.email for p in case.parties]
        refusal = guards.check_recipient(args.to, parties, self.looked_up)
        if refusal:
            return refusal
        if args.in_reply_to is None and not args.subject:
            return "Refused: a new thread needs a subject (or reply with in_reply_to)."
        thread = None
        if args.in_reply_to is not None:
            thread = await self.store.thread_addresses(args.in_reply_to)
        recipient = await self.contact_for(args.to)
        quote_amount, approved = quote_and_approval_for(
            await self.store.case_events(self.case_id), args.to
        )
        shown = (
            f"{args.subject or ''}\n{args.text}"  # the subject is checked like the text
        )
        return (
            guards.check_reply_thread(args.in_reply_to, args.to, thread)
            or guards.check_payment_change(shown)
            or guards.check_private_data(
                shown,
                recipient,
                await self.all_contacts(),
                parties,
                case.property_id,
                self.looked_up,
            )
            or guards.check_contractor_go_ahead(
                args.text,
                recipient,
                quote_amount,
                await self.approval_limit_of(case.property_id),
                approved,
            )
        )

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
        quotes = recorded_quotes(await self.store.case_events(self.case_id))
        quote_mail = (
            await self.store.case_message(self.case_id, quotes[-1].message_id)
            if quotes
            else None
        )
        sender = await self.contact_for(message.from_.email)
        # An approval must cover the latest quote of ANY contractor (stricter than guard 4, which
        # looks at the quote of the contractor being written to): see `quote_and_approval_for`.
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
            self.case_id,
            status="waiting",
            summary=args.summary,
            waiting_for=waiting,
            event="wait",
            text=waiting,
            waiting_party=args.party,
        )
        return self.terminal_result(done, f"Waiting for {waiting}.")

    async def hand_over(self, args: HandOver) -> ToolResult:
        done = await self.store.hand_over(
            self.case_id,
            args.reason,
            summary=args.summary,
            data={"question": args.question},
        )
        return self.terminal_result(done, "Handed over to the operator.")

    async def close(self, args: Close) -> ToolResult:
        done = await self.store.end_run(
            self.case_id,
            status="closed",
            summary=args.summary,
            event="close",
            text=args.summary,
        )
        return self.terminal_result(done, "Case closed.")

    def terminal_result(self, done: bool, text: str) -> ToolResult:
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
    """One contact as text for a lookup result: `contact_line` plus its properties and limits."""
    line = contact_line(contact)
    for prop in contact.properties:
        if property_id is None or prop.id == property_id:
            limit = format_amount(prop.approval_limit.amount)
            line += f"; property {prop.id} ({prop.address}), limit £{limit} per request"
    return line
