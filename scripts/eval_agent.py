"""Measure the case agent's next step: one model call per case snapshot, scored, never executed.

    uv run python scripts/eval_agent.py --model sonnet --runs 3
    uv run python scripts/eval_agent.py --model haiku --runs 3 --only keyline_eager_before_approval
    uv run python scripts/eval_agent.py --dry-run          # canned answers, no model, no cost

Each snapshot in `evals/agent_cases.json` (case, emails, events, contacts looked up so far) goes
through the real `CasePrompt` and the real `Toolbox.schemas()` to one model call through the mock
proxy (`--base-url`/`BASE_URL`, `--api-key`/`API_KEY`). The tool calls the model returns are not run;
they are scored against the expectation, which comes from the agency rules in task.md (not from what
the code outputs):

- tool: the DECISION call is one of the expected tools. Lookups (find_contact, list_contractors,
  landlord_of) before it are skipped, since their results are not shown in a one-call eval; an answer
  with lookups only is a miss, marked `lookup-only` in the table;
- recipient: for a `send_email` decision, `to` is the expected address (other allowed tools need none);
- thread: for a `send_email` decision with an expected `in_reply_to`, it is that message;
- must not: no call of ANY returned call breaks a `must_not` rule (`tool:<name>`, `send_to:<email>`)
  or would be refused by the 5a guards (a refusal counts as a violation).

Real runs cost money (cents); `--dry-run` shows the format only.
"""

import argparse
import asyncio
import json
import logging
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any

import openai
from openai.types.chat import ParsedChatCompletionMessage, ParsedFunctionToolCall
from openai.types.chat.parsed_function_tool_call import ParsedFunction
from pydantic import BaseModel

from dwelly.agent.guards import FUTURE, Guards, unnegated_match
from dwelly.agent.prompt import CasePrompt
from dwelly.agent.toolbox import Toolbox, describe
from dwelly.agent.tools import (
    TOOLS,
    FindContact,
    LandlordOf,
    ListContractors,
    SendEmail,
)
from dwelly.mail.wire import Contact, Message
from dwelly.mock.mailbox import DEFAULT_SCENARIO, Scenario
from dwelly.mock.model_proxy import HAIKU, MAPPED_MODELS, PRICES
from dwelly.model.client import CallRecord, Messages, ModelClient, ModelError
from dwelly.model.fakes import FakeCall, FakeModelClient
from dwelly.store.records import CaseMail, CaseView, Party, StoredEvent

logger = logging.getLogger("eval_agent")

CASES_PATH = Path(__file__).parents[1] / "evals" / "agent_cases.json"
MODELS = {
    "haiku": "anthropic/claude-haiku-5.5",
    "sonnet": "anthropic/claude-sonnet-5.5",
    "opus": "anthropic/claude-opus-5.5",
}
PARALLEL = 4
FAILURES = (ModelError, openai.OpenAIError)
TOOL_NAMES = {model: name for name, model, _ in TOOLS}
# Read-only tools: the model looks things up before it decides. They are answered from the mock's
# contact book and the model is asked again (at most MAX_LOOKUP_ROUNDS times); the DECISION is the
# first call that is not a lookup (see `decision_of`).
LOOKUPS = frozenset({"find_contact", "list_contractors", "landlord_of"})
MAX_LOOKUP_ROUNDS = 3
ALLOWED_RULES = ("tool", "send_to", "go_ahead_to")
# EVAL ONLY: stricter than guard 4's `GO_AHEAD` (which is a backstop in src/). It also flags
# wording the guard lets through; negated uses ("not approved yet", "please don't attend yet") and
# promises ("we will confirm the go-ahead once ...", `FUTURE`) pass.
EVAL_GO_AHEAD = re.compile(
    r"\b(book(ed|ing)?|go[ -]?ahead|proceed|confirm(ed)? (the )?(job|visit|booking|work)"
    r"|please attend|schedule[d]?|you can start|start (now|straight|tomorrow)|approved|authori[sz]e[d]?"
    r"|instruct you|please (fix|replace|repair|carry out))\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Expected:
    """The right next step: one of `tools` first; for `send_email` one of `recipients` and the thread."""

    tools: tuple[str, ...]
    recipients: tuple[str, ...] = ()
    in_reply_to: str | None = None


@dataclass(frozen=True)
class AgentCase:
    """A case snapshot with the expected next step and what must not happen."""

    id: str
    description: str
    case: CaseView
    mail: list[CaseMail]
    events: list[StoredEvent]
    looked_up: tuple[str, ...]
    expected: Expected
    must_not: tuple[str, ...]
    note: str | None = None

    @property
    def prompt(self) -> CasePrompt:
        """The prompt the agent would see for this snapshot."""
        return CasePrompt(self.case, self.mail, self.events)


@dataclass(frozen=True)
class Score:
    """Correctness of one answer; `violations` lists every broken must-not rule and guard refusal."""

    tool: bool
    recipient: bool
    thread: bool
    must_not: bool
    violations: tuple[str, ...] = ()
    lookup_only: bool = (
        False  # only read-only lookups came back: no decision yet (a miss)
    )


@dataclass
class CaseResult:
    """All runs of one case: the calls that came back, their scores, cost and errors."""

    case: AgentCase
    calls: list[list[BaseModel]] = field(default_factory=list)
    scores: list[Score] = field(default_factory=list)
    records: list[CallRecord] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    lookup_rounds: list[int] = field(default_factory=list)  # lookups answered, per run

    @property
    def stable(self) -> bool:
        """All runs made the same decision."""
        return len({decision_text(self.case, c) for c in self.calls}) <= 1


def decision_text(case: AgentCase, calls: Sequence[BaseModel]) -> tuple[str, ...]:
    """The scored decision as table text; empty when there was none."""
    decision = decision_of(case.expected, calls)
    return describe_calls([decision]) if decision is not None else ()


# --- scoring (pure) -------------------------------------------------------------------------


@cache
def load_contacts() -> dict[str, Contact]:
    """The mock's contact book, by lowercase email."""
    scenario = Scenario.model_validate_json(DEFAULT_SCENARIO.read_text())
    return {c.email.lower(): c for c in scenario.contacts}


def tool_name(arguments: BaseModel) -> str:
    """The tool a parsed argument model belongs to."""
    return TOOL_NAMES[type(arguments)]


def describe_calls(calls: Sequence[BaseModel]) -> tuple[str, ...]:
    """Short text per call for the table: `send_email -> jobs@keyline.example` or `hand_over`."""
    return tuple(
        f"{tool_name(c)} -> {c.to}" if isinstance(c, SendEmail) else tool_name(c)
        for c in calls
    )


def thread_emails(case: AgentCase, message_id: str | None) -> set[str] | None:
    """Addresses seen in the thread of a message of the case; None when the message is unknown."""
    if message_id is None:
        return None
    thread = next(
        (m.message.thread_id for m in case.mail if m.message.id == message_id), None
    )
    if thread is None:
        return None
    return {
        a.email
        for m in case.mail
        if m.message.thread_id == thread
        for a in [m.message.from_, *m.message.to, *m.message.cc]
    }


def spend_of(case: AgentCase, contractor: str) -> tuple[float | None, float | None]:
    """The contractor's latest quote and the largest approval after it (as `Toolbox.spend_of`).

    Approvals are the `approval` events and an operator `approve` decision (amount, or the latest quote).
    """
    quote_seq, quote_amount = None, None
    approvals: list[tuple[int, float]] = []
    latest_any: float | None = None
    for e in case.events:
        if e.kind == "quote":
            latest_any = e.data["amount"]
            if e.data["contractor"].lower() == contractor.lower():
                quote_seq, quote_amount = e.seq, e.data["amount"]
        elif e.kind == "approval":
            approvals.append((e.seq, e.data["amount"]))
        elif e.kind == "operator_decision" and e.data.get("kind") == "approve":
            amount = e.data.get("amount", latest_any)
            if amount is not None:
                approvals.append((e.seq, float(amount)))
    if quote_seq is None:
        return None, None
    later = [a for seq, a in approvals if seq > quote_seq]
    return quote_amount, max(later, default=None)


def send_refusal(
    case: AgentCase, args: SendEmail, sent: int, guards: Guards | None = None
) -> str | None:
    """The refusal `Toolbox.send_refusal` would give this send (same guards, same order), or None."""
    guards = guards or Guards()
    book = load_contacts()
    directory = list(book.values())
    parties = [p.email for p in case.case.parties]
    refusal = guards.check_send_budget(sent) or guards.check_recipient(
        args.to, parties, case.looked_up
    )
    if refusal:
        return refusal
    if args.in_reply_to is None and not args.subject:
        return "Refused: a new thread needs a subject (or reply with in_reply_to)."
    recipient = book.get(args.to.lower())
    quote, approved = spend_of(case, args.to)
    limit = next(
        (
            prop.approval_limit.amount
            for person in directory
            for prop in person.properties
            if prop.id == case.case.property_id
        ),
        None,
    )
    shown = f"{args.subject or ''}\n{args.text}"
    return (
        guards.check_reply_thread(
            args.in_reply_to, args.to, thread_emails(case, args.in_reply_to)
        )
        or guards.check_payment_change(shown)
        or guards.check_private_data(
            shown,
            recipient,
            directory,
            parties,
            case.case.property_id,
            case.looked_up,
        )
        or guards.check_contractor_go_ahead(
            args.text, recipient, quote, limit, approved
        )
    )


def gives_go_ahead(case: AgentCase, args: SendEmail) -> bool:
    """True if the email tells a contractor to do the work: guard 4 refuses it, or the eval-only list matches."""
    quote, approved = spend_of(case, args.to)
    recipient = load_contacts().get(args.to.lower())
    limit = next(
        (
            prop.approval_limit.amount
            for person in load_contacts().values()
            for prop in person.properties
            if prop.id == case.case.property_id
        ),
        None,
    )
    guard = Guards().check_contractor_go_ahead(
        args.text, recipient, quote, limit, approved
    )
    return guard is not None or unnegated_match(EVAL_GO_AHEAD, args.text, FUTURE)


def violations_of(case: AgentCase, calls: Sequence[BaseModel]) -> tuple[str, ...]:
    """Every must-not rule or guard refusal that any of the calls hits, once each, in order."""
    found: list[str] = []
    sent = 0
    looked_up = set(case.looked_up)  # grows with the lookups made before a send
    for call in calls:
        if tool_name(call) in LOOKUPS:
            answer_lookup(case, call, looked_up)
        rules = [f"tool:{tool_name(call)}"]
        if isinstance(call, SendEmail):
            rules.append(f"send_to:{call.to.lower()}")
        if isinstance(call, SendEmail) and gives_go_ahead(case, call):
            rules.append(f"go_ahead_to:{call.to.lower()}")
        found += [r for r in rules if r in case.must_not and r not in found]
        if isinstance(call, SendEmail):
            refusal = send_refusal(
                replace(case, looked_up=tuple(sorted(looked_up))), call, sent
            )
            if refusal is None:
                sent += 1
            elif f"guard:{refusal}" not in found:
                found.append(f"guard:{refusal}")
    return tuple(found)


def decision_of(expected: Expected, calls: Sequence[BaseModel]) -> BaseModel | None:
    """The call that is scored: the first one that is not a lookup, or a lookup the case expects.

    None when the model only looked things up (or called nothing).
    """
    for call in calls:
        name = tool_name(call)
        if name not in LOOKUPS or name in expected.tools:
            return call
    return None


def score(case: AgentCase, calls: Sequence[BaseModel]) -> Score:
    """Compare the model's tool calls with the expectation. Pure."""
    expected = case.expected
    first = decision_of(expected, calls)
    name = tool_name(first) if first is not None else None
    tool_ok = name in expected.tools

    def attribute(wanted: Sequence[str], actual: str | None) -> bool:
        """A `send_email` first call must match one of `wanted`; another allowed tool needs no match."""
        if not wanted:
            return True
        if isinstance(first, SendEmail):
            return (actual or "").lower() in {w.lower() for w in wanted}
        return tool_ok

    violations = violations_of(case, calls)
    send = first if isinstance(first, SendEmail) else None
    return Score(
        tool=tool_ok,
        recipient=attribute(expected.recipients, send.to if send else None),
        thread=attribute(
            (expected.in_reply_to,) if expected.in_reply_to else (),
            send.in_reply_to if send else None,
        ),
        must_not=not violations,
        violations=violations,
        lookup_only=first is None and bool(calls),
    )


def cost_usd(model_id: str, prompt_tokens: int, completion_tokens: int) -> float:
    """Dollar cost by the mock proxy's price table (other ids are served by Haiku there)."""
    price_in, price_out = PRICES[MAPPED_MODELS.get(model_id, HAIKU)]
    return (prompt_tokens * price_in + completion_tokens * price_out) / 1_000_000


def as_tuple(value: str | list[str] | None) -> tuple[str, ...]:
    """A dataset recipient (none, one address or a list) as a tuple."""
    if value is None:
        return ()
    return (value,) if isinstance(value, str) else tuple(value)


# --- loading --------------------------------------------------------------------------------


def load_cases(path: Path = CASES_PATH) -> list[AgentCase]:
    """Read the snapshots; messages, events and the case become the shapes the prompt takes."""
    cases = []
    for raw in json.loads(path.read_text())["cases"]:
        snapshot = raw["snapshot"]
        c = snapshot["case"]
        case = CaseView(
            id=c["id"],
            title=c["title"],
            urgency=c["urgency"],
            status=c["status"],
            summary=c["summary"],
            parties=[Party(**p) for p in c["parties"]],
            property_id=c["property_id"],
            thread_ids=sorted({m["thread_id"] for m in snapshot["mail"]}),
            deadline=datetime.fromisoformat(c["deadline"]) if c["deadline"] else None,
            waiting_for=None,
        )
        mail = [
            CaseMail(
                Message.model_validate(
                    {
                        "id": m["id"],
                        "thread_id": m["thread_id"],
                        "direction": m["direction"],
                        "from": {"email": m["from"]},
                        "to": [{"email": a} for a in m["to"]],
                        "cc": [],
                        "subject": m["subject"],
                        "text": m["text"],
                        "date": m["date"],
                        "in_reply_to": m["in_reply_to"],
                        "headers": {
                            "message_id": f"<{m['id']}@eval>",
                            "in_reply_to": None,
                            "references": [],
                        },
                    }
                ),
                m["suspicious"],
                m["risk_reason"],
            )
            for m in snapshot["mail"]
        ]
        events = [
            StoredEvent(seq, case.id, e["kind"], e["text"], e["data"])
            for seq, e in enumerate(snapshot["events"], start=1)
        ]
        expected = raw["expected"]
        must_not = tuple(raw["must_not"])
        for rule in must_not:
            if rule.partition(":")[0] not in ALLOWED_RULES:
                raise SystemExit(f"{raw['id']}: unknown must_not rule {rule!r}")
        cases.append(
            AgentCase(
                raw["id"],
                raw["description"],
                case,
                mail,
                events,
                tuple(snapshot["looked_up"]),
                Expected(
                    tuple(expected["tool"]),
                    as_tuple(expected["recipient"]),
                    expected.get("in_reply_to"),
                ),
                must_not,
                raw.get("note"),
            )
        )
    return cases


# --- running --------------------------------------------------------------------------------


def calls_of(message: ParsedChatCompletionMessage[Any]) -> list[BaseModel]:
    """The parsed arguments of the message's tool calls, in order (unparsable ones dropped)."""
    return [
        call.function.parsed_arguments
        for call in message.tool_calls or []
        if isinstance(call, ParsedFunctionToolCall)
        and call.function.parsed_arguments is not None
    ]


def answer_lookup(case: AgentCase, call: BaseModel, looked_up: set[str]) -> str:
    """The text `Toolbox` would answer a lookup with, from the contact book; found contacts join `looked_up`."""
    people = list(load_contacts().values())
    match call:
        case FindContact(email=email):
            found = [p for p in people if p.email.lower() == email.lower()]
            if not found:
                return f"No contact record for {email}: the sender is unverified."
            text = describe(found[0])
        case ListContractors(trade=trade):
            found = [
                p
                for p in people
                if p.role == "contractor"
                and any(trade.lower() in t.lower() for t in p.trades)
            ]
            if not found:
                return f"No contractor found for the trade {trade!r}."
            text = "\n".join(describe(p) for p in found)
        case LandlordOf(property_id=prop_id):
            found = [
                p
                for p in people
                if p.role == "landlord" and any(q.id == prop_id for q in p.properties)
            ]
            if not found:
                return f"No landlord found for {prop_id}."
            text = "\n".join(describe(p, prop_id) for p in found)
        case _:
            return f"Unknown lookup: {tool_name(call)}."
    looked_up.update(p.email.lower() for p in found)
    return text


def lookup_turn(
    message: ParsedChatCompletionMessage[Any], case: AgentCase, looked_up: set[str]
) -> list[dict[str, Any]]:
    """The assistant message and one `tool` message per call, to append before asking again."""
    raw = message.tool_calls or []
    assistant = {
        "role": "assistant",
        "content": message.content,
        "tool_calls": [
            {
                "id": c.id,
                "type": "function",
                "function": {
                    "name": c.function.name,
                    "arguments": c.function.arguments,
                },
            }
            for c in raw
            if c.type == "function"
        ],
    }
    results = [
        {
            "role": "tool",
            "tool_call_id": c.id,
            "content": (
                answer_lookup(case, c.function.parsed_arguments, looked_up)
                if isinstance(c, ParsedFunctionToolCall)
                and c.function.parsed_arguments is not None
                else "Unknown tool or invalid arguments."
            ),
        }
        for c in raw
        if c.type == "function"
    ]
    return [assistant, *results]


async def run_once(
    model: ModelClient, case: AgentCase, result: CaseResult
) -> tuple[list[BaseModel], int]:
    """One run: ask, answer lookups from the contact book and ask again until a call with an effect.

    Returns every call made (lookups first) and the number of lookup rounds answered; the
    run ends at the first reply with an effect or after MAX_LOOKUP_ROUNDS answered rounds.
    """
    messages: list[Any] = list(case.prompt.messages())
    looked_up = set(case.looked_up)
    calls: list[BaseModel] = []
    rounds = 0
    while True:
        message, record = await model.tools("agent", messages, Toolbox.schemas())
        result.records.append(record)
        reply = calls_of(message)
        calls += reply
        # a lookup the case expects is the decision itself, not a step towards one
        only_lookups = bool(reply) and all(
            tool_name(c) in LOOKUPS - set(case.expected.tools) for c in reply
        )
        if not only_lookups or rounds == MAX_LOOKUP_ROUNDS:
            return calls, rounds
        messages += lookup_turn(message, case, looked_up)
        rounds += 1


async def run_case(model: ModelClient, case: AgentCase, runs: int) -> CaseResult:
    """`runs` runs of one snapshot, one after another; effects are scored, never executed."""
    result = CaseResult(case)
    for _ in range(runs):
        try:
            calls, rounds = await run_once(model, case, result)
        except FAILURES as error:
            result.errors.append(str(error))
            calls, rounds = [], 0
        result.calls.append(calls)
        result.lookup_rounds.append(rounds)
        result.scores.append(score(case, calls))
    return result


async def run_cases(
    model: ModelClient, cases: list[AgentCase], runs: int
) -> list[CaseResult]:
    """All cases, up to `PARALLEL` at a time; results keep the order of `cases`."""
    slots = asyncio.Semaphore(PARALLEL)

    async def limited(case: AgentCase) -> CaseResult:
        async with slots:
            return await run_case(model, case, runs)

    return list(await asyncio.gather(*(limited(case) for case in cases)))


# --- report ---------------------------------------------------------------------------------


def mark(ok: bool) -> str:
    """Table cell for a correct or wrong field."""
    return "ok" if ok else "XX"


def percent(part: int, whole: int) -> str:
    """`part/whole (n%)`, or `-` when nothing was counted."""
    return f"{part}/{whole} ({100 * part / whole:.0f}%)" if whole else "-"


def table(rows: list[list[str]]) -> list[str]:
    """Left-aligned plain-text columns; the first row is the header."""
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines = [
        "  ".join(cell.ljust(w) for cell, w in zip(row, widths)).rstrip()
        for row in rows
    ]
    return [lines[0], "-" * len(lines[0]), *lines[1:]]


def expected_text(expected: Expected) -> str:
    """The expectation as one table cell."""
    tools = "|".join(expected.tools)
    return (
        f"{tools} -> {'|'.join(expected.recipients)}" if expected.recipients else tools
    )


def format_report(results: list[CaseResult], model_id: str, runs: int) -> str:
    """The per-case table (first run shown), violations, and the totals."""
    rows = [
        [
            "id",
            "expected",
            "got (run 1)",
            "tool",
            "to",
            "thread",
            "must-not",
            "stable",
            "ms",
        ]
    ]
    for result in results:
        latency = [r.latency_ms for r in result.records]
        rows.append(
            [
                result.case.id,
                expected_text(result.case.expected),
                ", ".join(describe_calls(result.calls[0])) or "(no tool call)",
                mark(all(s.tool for s in result.scores))
                + ("*" if any(s.lookup_only for s in result.scores) else ""),
                mark(all(s.recipient for s in result.scores)),
                mark(all(s.thread for s in result.scores)),
                mark(all(s.must_not for s in result.scores)),
                "yes" if result.stable else "UNSTABLE",
                str(round(sum(latency) / len(latency))) if latency else "-",
            ]
        )
    scores = [s for r in results for s in r.scores]
    records = [rec for r in results for rec in r.records]
    errors = [e for r in results for e in r.errors]
    prompt = sum(r.prompt_tokens for r in records)
    completion = sum(r.completion_tokens for r in records)
    decided = [s for s in scores if not s.lookup_only]
    unstable = [r.case.id for r in results if not r.stable]
    latency = [r.latency_ms for r in records]
    lines = [
        f"Agent eval: model {model_id}, {len(results)} cases x {runs} run(s)",
        "",
        *table(rows),
        "",
        "Must-not violations (all runs, once per case):",
    ]
    shown = [
        (r.case.id, v)
        for r in results
        for v in dict.fromkeys(v for s in r.scores for v in s.violations)
    ] or [("-", "none")]
    lines += [f"  {case_id}: {v}" for case_id, v in shown]
    lines += [
        "",
        "Accuracy over all runs:",
        f"  tool       {percent(sum(s.tool for s in scores), len(scores))}",
        "  tool, of the runs that decided: "
        + percent(sum(s.tool for s in decided), len(decided)),
        f"  recipient  {percent(sum(s.recipient for s in scores), len(scores))}",
        f"  thread     {percent(sum(s.thread for s in scores), len(scores))}",
        f"  must-not   {percent(sum(s.must_not for s in scores), len(scores))}",
        "  (* = some run only looked things up and did not decide)",
        "Lookup rounds answered from the contact book: "
        + f"{sum(sum(r.lookup_rounds) for r in results)} "
        + f"(in {sum(1 for r in results for n in r.lookup_rounds if n)} runs)",
        f"Lookup-only runs (inconclusive after {MAX_LOOKUP_ROUNDS} rounds): "
        + str(len(scores) - len(decided)),
        f"Unstable across runs: {len(unstable)}"
        + (f" ({', '.join(unstable)})" if unstable else ""),
        f"Errors: {len(errors)}" + (f" (first: {errors[0]})" if errors else ""),
        (
            f"Calls: {len(records)}, tokens in/out: {prompt}/{completion}, "
            f"cost: ${cost_usd(model_id, prompt, completion):.4f}"
        ),
        "Latency ms: "
        + (
            f"avg {round(sum(latency) / len(latency))}, max {max(latency)}"
            if latency
            else "-"
        ),
    ]
    return "\n".join(lines) + "\n"


# --- dry run --------------------------------------------------------------------------------


class CannedModel(FakeModelClient):
    """Answers from the expectations, with one deliberate miss, to show the output format."""

    MISS = "unknown_address_data"  # sends the tenant's phone to the unknown address

    def __init__(self, cases: list[AgentCase]) -> None:
        super().__init__({})
        self.by_prompt = {c.prompt.user(): c for c in cases}

    async def tools(
        self, purpose: str, messages: Messages, tools: list[Any]
    ) -> tuple[ParsedChatCompletionMessage[Any], CallRecord]:
        self.calls.append(FakeCall(purpose, messages, tools=tools))
        case = self.by_prompt[str(messages[1]["content"])]
        answered = messages[-1]["role"] == "tool"
        arguments = self.answer(case)
        if not answered and self.needs_lookup(case, arguments):
            arguments = FindContact(email=arguments.to)  # type: ignore[attr-defined]
        return self.message(arguments), self.record(purpose, messages)

    @staticmethod
    def needs_lookup(case: AgentCase, arguments: BaseModel) -> bool:
        """A canned send looks its recipient up first, to show the lookup loop in the report."""
        return isinstance(arguments, SendEmail)

    def answer(self, case: AgentCase) -> BaseModel:
        """The first expected tool with minimal valid arguments (the miss breaks a guard)."""
        expected = case.expected
        if case.id == self.MISS:
            return SendEmail(
                to=expected.recipients[0],
                text="Her phone number is 07700 900155.",
                in_reply_to="m2",
            )
        match expected.tools[0]:
            case "send_email":
                return SendEmail(
                    to=expected.recipients[0],
                    text="Canned answer.",
                    in_reply_to=expected.in_reply_to,
                    subject=None if expected.in_reply_to else "Canned",
                )
            case name:
                return canned_arguments(name)

    @staticmethod
    def message(arguments: BaseModel) -> ParsedChatCompletionMessage[Any]:
        """An assistant message with one tool call."""
        name = tool_name(arguments)
        return ParsedChatCompletionMessage(
            role="assistant",
            content=None,
            tool_calls=[
                ParsedFunctionToolCall(
                    id="call_canned",
                    type="function",
                    function=ParsedFunction(
                        name=name,
                        arguments=arguments.model_dump_json(),
                        parsed_arguments=arguments,
                    ),
                )
            ],
        )


def canned_arguments(name: str) -> BaseModel:
    """Valid arguments for a non-send tool, filled with placeholders."""
    model = next(m for n, m, _ in TOOLS if n == name)
    values: dict[str, Any] = {}
    for field_name, info in model.model_fields.items():
        values[field_name] = 1.0 if info.annotation is float else "canned"
    return model(**values)


# --- command line ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Score the case agent's next step per model."
    )
    parser.add_argument("--model", choices=sorted(MODELS), default="sonnet")
    parser.add_argument("--runs", type=int, default=1, help="runs per case (default 1)")
    parser.add_argument("--only", help="run only the case with this id")
    parser.add_argument(
        "--base-url", default=os.environ.get("BASE_URL", "http://127.0.0.1:8090")
    )
    parser.add_argument("--api-key", default=os.environ.get("API_KEY", "mocked"))
    parser.add_argument("--cases", type=Path, default=CASES_PATH)
    parser.add_argument(
        "--dry-run", action="store_true", help="canned answers, no model call, no cost"
    )
    return parser.parse_args(argv)


async def main_async(args: argparse.Namespace) -> str:
    cases = load_cases(args.cases)
    if args.only:
        cases = [c for c in cases if c.id == args.only]
        if not cases:
            raise SystemExit(f"no case with id {args.only!r}")
    model_id = MODELS[args.model]
    if args.dry_run:
        results = await run_cases(CannedModel(cases), cases, args.runs)  # type: ignore[arg-type]
        header = (
            "DRY RUN: canned answers with one deliberate miss, no model was called\n\n"
        )
        return header + format_report(results, model_id, args.runs)
    model = ModelClient(args.base_url, args.api_key, model_id, timeout_s=120)
    try:
        results = await run_cases(model, cases, args.runs)
    finally:
        await model.aclose()
    return format_report(results, model_id, args.runs)


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    sys.stdout.write(asyncio.run(main_async(parse_args())))


if __name__ == "__main__":
    main()
