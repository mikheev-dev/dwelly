"""The case agent's tools: `Toolbox`, bound to one case and one run.

The model chooses the steps; the tools enforce the agency's content rules in code (`guards`) and
every refusal comes back to the model as text. A go-ahead to a contractor is its own tool,
`authorise_work`, checked on case state (`spend.authorisation_for`); an ordinary email to a contractor
who is not authorised yet is shown to `ContractorJudge` first (phase 5e). The tool loop (`CaseAgent`, `agent/loop.py`) uses
`Toolbox.schemas()` for the model call and `Toolbox.dispatch()` for each tool call, after its own
`gate` (news, case taken, triage pending, send budget). The schemas need no instance, so the
next-action eval can show them to a model without executing. Emails go out through `Outbox` (D20).
"""

import logging
from collections.abc import Awaitable, Callable
from typing import Any

import openai
from openai import pydantic_function_tool
from openai.types.chat import ParsedFunctionToolCall
from pydantic import BaseModel

from dwelly.agent.guards import Guards, format_amount
from dwelly.agent.judge import ContractorJudge
from dwelly.agent.outbox import Outbox
from dwelly.agent.prompt import contact_line, strip_quoted
from dwelly.agent.spend import (
    Authorisation,
    authorisation_for,
    authorised_text,
    is_authorised,
    recorded_quotes,
)
from dwelly.agent.tools import (
    TOOLS,
    AuthoriseWork,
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
from dwelly.core.log import event, log_context, shorten
from dwelly.mail.api import ApiError, MailboxApi
from dwelly.mail.wire import Contact, parse_time
from dwelly.model.client import ModelError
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
    run. `dispatch` runs a model's tool call; `run_parsed` runs one parsed argument model. Without a
    `judge` (tests, the eval) emails to contractors are not judged.
    """

    def __init__(
        self,
        case_id: int,
        run_id: str,
        store: Store,
        api: MailboxApi,
        guards: Guards | None = None,
        judge: ContractorJudge | None = None,
    ) -> None:
        self.case_id = case_id
        self.run_id = run_id
        self.store = store
        self.api = api
        self.guards = guards or Guards()
        self.judge = judge
        self.outbox = Outbox(store, api)
        # Set by the agent loop: its `gate`, asked again right before an email goes out (the judge
        # takes time, during which news or a person may have arrived). None: no recheck.
        self.recheck: Callable[[], Awaitable[ToolResult | None]] | None = None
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
            AuthoriseWork: self.authorise_work,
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
        logger.info(
            "%s: %s",
            tool,
            shorten(text, 100),
            extra=event("refused", case=self.case_id),
        )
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

    # --- send_email and authorise_work ------------------------------------------------------------

    async def send_email(self, args: SendEmail) -> ToolResult:
        """Check the guards (and the judge, for a contractor not yet authorised), then send."""
        refusal = await self.check_send(args) or await self.judge_refusal(args)
        if refusal is not None:
            return self.refuse("send_email", refusal)
        return await self.deliver(args)

    async def authorise_work(self, args: AuthoriseWork) -> ToolResult:
        """Check the case state, then the send guards; send the go-ahead and record `authorised`."""
        contact = await self.contact_for(args.contractor)
        if contact is None or contact.role != "contractor":
            return self.refuse(
                "authorise_work",
                f"Refused: {args.contractor} is not a contractor in the contact book; "
                "authorise_work is only for a contractor.",
            )
        allowed = await self.authorisation(args.contractor)
        mail = SendEmail(
            to=args.contractor,
            text=args.text,
            in_reply_to=args.in_reply_to,
            subject=args.subject,
        )
        refusal = allowed if isinstance(allowed, str) else await self.check_send(mail)
        if refusal is not None:
            return self.refuse("authorise_work", refusal)
        assert isinstance(allowed, Authorisation)
        result = await self.deliver(mail)
        if result.ok:
            await self.store.record_authorisation(
                self.case_id,
                args.contractor,
                allowed.amount,
                allowed.basis,
                authorised_text(contact.name, allowed),
            )
        return result

    async def authorisation(self, contractor: str) -> Authorisation | str:
        """`spend.authorisation_for` on the case as it is now: events, property limit, urgency."""
        case = await self.store.case(self.case_id)
        assert case is not None, f"case {self.case_id} vanished"
        return authorisation_for(
            await self.store.case_events(self.case_id),
            contractor,
            await self.approval_limit_of(case.property_id),
            case.urgency == "emergency",
        )

    async def deliver(self, args: SendEmail) -> ToolResult:
        """Send a checked email through `Outbox`; a send that may have gone out counts.

        The agent's gate is asked once more first: its refusal (news, a person took the case) wins.
        """
        if self.recheck is not None:
            stopped = await self.recheck()
            if stopped is not None:
                return self.refuse("send", stopped.text)
        contact = await self.contact_for(args.to)
        to = Party.from_contact(contact) if contact else Party(args.to)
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
        """The first rule that says no to this email, or None: budget, recipient, thread, personal data."""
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
        shown = (
            f"{args.subject or ''}\n{args.text}"  # the subject is checked like the text
        )
        return guards.check_reply_thread(
            args.in_reply_to, args.to, thread
        ) or guards.check_private_data(
            shown,
            await self.contact_for(args.to),
            await self.all_contacts(),
            parties,
            case.property_id,
            self.looked_up,
        )

    async def judge_refusal(self, args: SendEmail) -> str | None:
        """Ask the judge about an email to a contractor who has no `authorised` event yet.

        A judge that fails refuses the email (fail closed): the model is told to call
        `authorise_work` if the email lets work start, otherwise to try again. Its model call is
        stored like any other.
        """
        recipient = await self.contact_for(args.to)
        if self.judge is None or recipient is None or recipient.role != "contractor":
            return None
        if is_authorised(await self.store.case_events(self.case_id), args.to):
            return None
        try:
            verdict, record = await self.judge.judge(args.text, args.subject)
        except (ModelError, openai.OpenAIError) as error:
            await self.record_judge_failure(error, "contractor judge")
            return (
                "Refused: could not check this email. If it lets the work start, call "
                "authorise_work first; otherwise try again."
            )
        await self.store.record_model_call(record, self.case_id, run_id=self.run_id)
        if not verdict.authorises:
            return None
        return (
            f"Refused: this email reads as a go-ahead to the contractor ({verdict.reason}). "
            "To authorise work use authorise_work; to ask about price, time or access, "
            "word it as a question."
        )

    async def record_judge_failure(self, error: Exception, what: str) -> None:
        """Log a failed judge call and store its model call."""
        logger.warning("toolbox: %s failed, refusing: %s", what, error)
        failed = getattr(error, "record", None)
        if failed is not None:
            await self.store.record_model_call(
                failed, self.case_id, error=str(error), run_id=self.run_id
            )

    async def approval_judge_refusal(self, text: str, amount: float) -> str | None:
        """Ask the judge whether the landlord's email approves `amount`; refuses when it does not or fails."""
        if self.judge is None:
            return None
        try:
            verdict, record = await self.judge.approves(strip_quoted(text), amount)
        except (ModelError, openai.OpenAIError) as error:
            await self.record_judge_failure(error, "approval judge")
            return (
                "Refused: could not check this email as an approval. Try record_approval "
                "again, or hand_over."
            )
        await self.store.record_model_call(record, self.case_id, run_id=self.run_id)
        if verdict.approves:
            return None
        return (
            f"Refused: this email does not read as an approval of £{format_amount(amount)} "
            f"({verdict.reason}). Ask the landlord again, or hand_over."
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
        refusal = self.guards.check_quote_source(
            sender, args.contractor, message.direction == "inbound"
        ) or self.guards.check_quote_amount(args.amount, new_text)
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
        # An approval must cover the latest quote of ANY contractor (stricter than authorise_work,
        # which looks at the quote of the contractor it authorises): see `authorisation_for`.
        refusal = self.guards.check_approval(
            sender,
            message.direction == "inbound",
            case.property_id,
            args.amount,
            quotes[-1].amount if quotes else None,
            parse_time(message.date),
            parse_time(quote_mail.date) if quote_mail else None,
        )
        if refusal is None:
            refusal = await self.approval_judge_refusal(message.text, args.amount)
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
