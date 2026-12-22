"""`CaseAgent`: one run of the case agent, a bounded tool loop over `Toolbox` (D3, D11, D13, D20).

One run, top to bottom (`CaseAgent.run`)::

    start_run
       Store.reconcile_sends      settle sends a crash left open (D20)
       Store.load_run_snapshot    case + events + mail + seen_upto, one transaction under the row lock
       not open/waiting ───────────────────────────────────────────► RunResult(handled=False)
       send outcome unknown → Store.hand_over ─────────────────────► RunResult(handled=True)
       sync behind an earlier send ────────────────────────────────► RunResult(handled=False)
       StaffDecisions             operator send_text / close by code
            that was all ──────────────────────────────────────────► RunResult(handled=True)
            more for the model → Store.load_run_snapshot again
       start_state                RunState: first prompt (CasePrompt + KnownFacts)
    for each of at most MAX_CALLS steps:
       catch_up                   Store.news_after(seen_upto): case refreshed, news into the conversation
       not open/waiting ───────────────────────────────────────────► RunResult(handled=False)
       ask_model                  ModelClient.tools(conversation, Toolbox.schemas()); call stored
       for each tool call:
            gate                  every code-side refusal, in order (see `gate`)
            Toolbox.dispatch      content rules (`Guards`) inside the tool, then the effect
            terminal tool ─────────────────────────────────────────► RunResult(handled=ok)
       add_queued_news            news the gate found, after this step's tool results
    out of steps → Store.hand_over("agent did not finish") ────────► RunResult(handled=True)

The caller (`Dispatcher`) owns the claim: `finish_case(seen_upto)` after a handled run,
`release_claim` after an unhandled one or an exception.
"""

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from openai import ContentFilterFinishReasonError, LengthFinishReasonError
from openai.types.chat import ParsedChatCompletionMessage, ParsedFunctionToolCall

from dwelly.agent.judge import ContractorJudge
from dwelly.agent.narrate import model_line, news_line, run_reason, tool_line
from dwelly.agent.outbox import Outbox
from dwelly.agent.prompt import CasePrompt, KnownFacts
from dwelly.agent.staff import StaffDecisions, pending_code_decisions
from dwelly.agent.toolbox import Toolbox
from dwelly.agent.tools import ToolResult
from dwelly.core.log import event, log_context
from dwelly.mail.api import ApiError, MailboxApi
from dwelly.model.client import Messages, ModelClient, ModelError
from dwelly.store.records import CaseView, RunSnapshot
from dwelly.store.store import RUNNABLE_STATUSES, Store

logger = logging.getLogger(__name__)

PURPOSE = "case_agent"  # the `purpose` of the agent's model calls
MAX_CALLS = 8  # model calls in one run
# Replies the model gave that the SDK could not use (cut off, filtered): handled like a bad call.
UNUSABLE_REPLY = (ModelError, LengthFinishReasonError, ContentFilterFinishReasonError)
# Tools with an outside effect (D11); `gate` checks the send budget for them.
SEND_TOOLS = frozenset({"send_email", "authorise_work"})
# Tools that pass `gate` before they run: a send, and the terminal tools (they change the status).
GATED_TOOLS = SEND_TOOLS | {"wait_for", "hand_over", "close"}

NO_TOOL = (
    "Call a tool. End the run with wait_for (waiting for a named person), "
    "hand_over (a person must decide) or close (nothing is left to do)."
)
BAD_CALL = "Your last reply could not be used (invalid tool arguments, or it was cut off). Call a tool with valid, short arguments."
STALE = (
    "Refused: new information arrived while you were working (it follows below). "
    "Nothing was done; re-plan with it and call the tools again."
)
TRIAGE_PENDING = (
    "Refused: an email from someone in this case is still waiting for triage (sorting). "
    "Nothing was done; call wait_for or try again with the next step."
)
TAKEN = "Refused: a person has taken this case. Nothing was done; stop now."
SEND_UNKNOWN = "send outcome unknown: an earlier email may or may not have gone out"
ARGS_LIMIT = 160  # characters of a `tool` event's argument summary
VALUE_LIMIT = 60  # characters of one argument in it


@dataclass(frozen=True)
class AgentTiming:
    """How long a send waits for triage to catch up with a party's new email (seconds)."""

    pending_wait_s: float = 5.0
    pending_poll_s: float = 0.1


@dataclass(frozen=True)
class RunResult:
    """How a run ended. `handled` False: give the case back untouched (postponed, or a person has it).

    `seen_upto` is the newest run-event the run saw; the dispatcher stores it as `handled_upto`.
    """

    handled: bool
    seen_upto: int


@dataclass
class RunState:
    """What one run keeps between steps: the case as last read, the toolbox, the conversation, what it saw."""

    case: CaseView
    run_id: str
    toolbox: Toolbox
    conversation: Messages
    seen_upto: int  # newest run-event the run has read (becomes `handled_upto`)
    # News `gate` found during this step: no tool runs until the model has read it, and it is
    # added to the conversation after this step's tool results.
    queued_news: list[str] = field(default_factory=list)

    @property
    def case_id(self) -> int:
        return self.case.id

    @property
    def news_unread(self) -> bool:
        return bool(self.queued_news)

    def add_user(self, text: str) -> None:
        self.conversation.append({"role": "user", "content": text})

    def add_assistant(
        self, content: str | None, tool_calls: list[Any] | None = None
    ) -> None:
        message: dict[str, Any] = {"role": "assistant", "content": content}
        if tool_calls:
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.function.name,
                        "arguments": call.function.arguments,
                    },
                }
                for call in tool_calls
            ]
        self.conversation.append(message)

    def add_tool_result(self, call_id: str, text: str) -> None:
        self.conversation.append(
            {"role": "tool", "tool_call_id": call_id, "content": text}
        )

    def add_queued_news(self) -> None:
        """Put the news `gate` found during this step into the conversation, after the tool results."""
        for text in self.queued_news:
            self.add_user(text)
        self.queued_news.clear()


def still_runnable(case: CaseView) -> bool:
    """True while the case is the agent's (open or waiting); a person (`manual`, `needs_operator`) or `closed` ends the run."""
    return case.status in RUNNABLE_STATUSES


class CaseAgent:
    """Runs one case: `run(case_id, run_id)`. Built once; every run gets its own `Toolbox` and `RunState`.

    `judge` checks emails to contractors who are not authorised yet (None: no judge, as in most tests).
    """

    def __init__(
        self,
        store: Store,
        api: MailboxApi,
        model: ModelClient,
        timing: AgentTiming | None = None,
        judge: ContractorJudge | None = None,
    ) -> None:
        self.store = store
        self.api = api
        self.model = model
        self.judge = judge
        self.timing = timing or AgentTiming()
        self.staff = StaffDecisions(store, Outbox(store, api))

    async def run(self, case_id: int, run_id: str) -> RunResult:
        """One run. Exceptions (model, database) reach the caller, which releases the claim."""
        with log_context(case_id=str(case_id), run_id=run_id):
            started = await self.start_run(case_id, run_id)
            if isinstance(started, RunResult):
                result = started
            else:
                result = await self.run_steps(started)
            outcome = "handled" if result.handled else "given back, runs again later"
            logger.info(outcome, extra=event("run_end", case=case_id))
            return result

    # --- before the first model call -----------------------------------------------------------

    async def start_run(self, case_id: int, run_id: str) -> RunState | RunResult:
        """Everything before the first model call; a RunResult when the run needs no model.

        Reads the case once (`load_run_snapshot`), after the sends a crash left open are settled;
        reads it once more only when an operator decision was carried out and the model still has work.
        """
        reconciled = await self.store.reconcile_sends(case_id)
        snapshot = await self.store.load_run_snapshot(case_id)
        if not still_runnable(snapshot.case):
            return RunResult(handled=False, seen_upto=0)
        logger.info(
            "start: %s", run_reason(snapshot.events), extra=event("run", case=case_id)
        )
        if reconciled.unknown:
            await self.store.hand_over(case_id, SEND_UNKNOWN)
            return RunResult(handled=True, seen_upto=snapshot.seen_upto)
        if not reconciled.ready:
            logger.info("waiting for the poller to see an earlier send")
            return RunResult(handled=False, seen_upto=0)
        decisions = pending_code_decisions(snapshot.events)
        if decisions:
            if await self.staff.carry_out_decisions(snapshot, decisions):
                return RunResult(handled=True, seen_upto=snapshot.seen_upto)
            snapshot = await self.store.load_run_snapshot(case_id)
        return await self.start_state(snapshot, run_id)

    async def start_state(self, snapshot: RunSnapshot, run_id: str) -> RunState:
        """The run's state with the first prompt: the case, its known facts, mail and events."""
        toolbox = Toolbox(
            snapshot.case.id, run_id, self.store, self.api, judge=self.judge
        )
        try:
            facts = KnownFacts.from_contacts(
                snapshot.case, await toolbox.all_contacts()
            )
        except ApiError as error:  # the facts save lookups; the run works without them
            logger.warning("agent: no known facts, the contacts API failed: %s", error)
            facts = None
        if facts is not None:
            toolbox.looked_up.update(facts.verified_emails())
        prompt = CasePrompt(snapshot.case, snapshot.mail, snapshot.events, facts)
        state = RunState(
            case=snapshot.case,
            run_id=run_id,
            toolbox=toolbox,
            conversation=prompt.messages(),
            seen_upto=snapshot.seen_upto,
        )
        # The judge takes time: the gate is asked again right before an email goes out.
        toolbox.recheck = lambda: self.gate(state, "send_email")
        return state

    # --- the steps -------------------------------------------------------------------------------

    async def run_steps(self, state: RunState) -> RunResult:
        """At most MAX_CALLS model calls; the run ends on a terminal tool, a person taking the case, or out of steps."""
        for step in range(1, MAX_CALLS + 1):
            news = await self.catch_up(state)
            if not still_runnable(state.case):
                logger.info(
                    "a person has the case, stopping",
                    extra=event("run", case=state.case_id),
                )
                return RunResult(handled=False, seen_upto=state.seen_upto)
            if news is not None:
                state.add_user(news)
            reply = await self.ask_model(state, step)
            if reply is None:
                continue
            ended = await self.apply_tool_calls(state, reply)
            if ended is not None:
                return ended
        logger.warning("agent: no terminal tool after %d calls", MAX_CALLS)
        await self.store.hand_over(state.case_id, "agent did not finish")
        return RunResult(handled=True, seen_upto=state.seen_upto)

    async def catch_up(self, state: RunState) -> str | None:
        """Read what the run has not seen: refreshes `state.case`, moves `seen_upto`; the news as prompt text, or None.

        The only place `state.case` and `seen_upto` change after the start.
        """
        news = await self.store.news_after(state.case_id, state.seen_upto)
        state.case = news.case
        if not news.events:
            return None
        state.seen_upto = news.events[-1].seq
        logger.debug("agent: news: %s", [e.kind for e in news.events])
        line = news_line(news.mail, news.case.parties)
        if line is not None:
            logger.info(line, extra=event("run", case=state.case_id))
        return CasePrompt(news.case, news.mail, news.events).news()

    async def ask_model(
        self, state: RunState, step: int
    ) -> ParsedChatCompletionMessage[Any] | None:
        """One model call, stored in `model_calls`; None when the reply was unusable (the model is told).

        A call whose arguments failed validation is stored too, with its error.
        """
        try:
            reply, record = await self.model.tools(
                PURPOSE, list(state.conversation), Toolbox.schemas()
            )
        except UNUSABLE_REPLY as error:
            logger.warning("agent: step %d: %s", step, error)
            record = getattr(error, "record", None)
            if record is not None:
                await self.store.record_model_call(
                    record, state.case_id, error=str(error), run_id=state.run_id
                )
            state.add_user(BAD_CALL)
            return None
        await self.store.record_model_call(
            record, case_id=state.case_id, run_id=state.run_id
        )
        tools = [
            c.function.name for c in reply.tool_calls or [] if c.type == "function"
        ]
        logger.info(model_line(record, tools), extra=event("model", case=state.case_id))
        return reply

    async def apply_tool_calls(
        self, state: RunState, reply: ParsedChatCompletionMessage[Any]
    ) -> RunResult | None:
        """Run the tool calls of one reply in order; a RunResult when a terminal tool ended the run."""
        calls = [c for c in reply.tool_calls or [] if c.type == "function"]
        if not calls:
            state.add_assistant(reply.content or "")
            state.add_user(NO_TOOL)
            return None
        state.add_assistant(reply.content, calls)
        for call in calls:
            result = await self.run_tool(state, call)
            self.log_tool(state, call, result)
            state.add_tool_result(call.id, result.text)
            if result.terminal:
                return RunResult(handled=result.ok, seen_upto=state.seen_upto)
        state.add_queued_news()
        return None

    def log_tool(
        self, state: RunState, call: ParsedFunctionToolCall, result: ToolResult
    ) -> None:
        """An INFO line for an outcome worth reading (`narrate.tool_line`); the rest at DEBUG."""
        name = call.function.name
        line = tool_line(
            name, call.function.parsed_arguments, result, state.case.parties
        )
        if line is None:
            logger.debug(
                "agent: %s -> ok=%s terminal=%s", name, result.ok, result.terminal
            )
        else:
            kind, text = line
            logger.info(text, extra=event(kind, case=state.case_id))

    async def run_tool(
        self, state: RunState, call: ParsedFunctionToolCall
    ) -> ToolResult:
        """One tool call: the code-side `gate` first, then the tool itself; a `tool` event either way.

        The event is for the cabinet only (the model never sees it as history).
        """
        name = call.function.name
        result = await self.gate(state, name)
        if result is None:
            result = await state.toolbox.dispatch(call)
        await self.store.record_tool_call(
            state.case_id,
            name,
            tool_args_summary(call.function.arguments),
            result.ok,
            "" if result.ok else result.text,
        )
        return result

    # --- the gate (D11) ----------------------------------------------------------------------------

    async def gate(self, state: RunState, tool: str) -> ToolResult | None:
        """Every code-side refusal before a tool runs, in this order; None to go ahead.

        1. news found earlier in this step that the model has not read → STALE (any tool);
           lookups and record_* stop here, the rest is for sends and terminal tools;
        2. a send when the run may send no more → the run ends in a hand-over;
        3. a person took the case, or triage handed it over → TAKEN;
        4. news since the last look → STALE, the news queued for after the tool results;
        5. an email from a party still waits for triage after `pending_wait_s` → TRIAGE_PENDING
           (once triaged it is news, so 4 is checked again after the wait).
        Content rules (who may get what) are not here: `Guards`, applied inside `Toolbox`.
        """
        if state.news_unread:
            return ToolResult(STALE, ok=False)
        if tool not in GATED_TOOLS:
            return None
        if tool in SEND_TOOLS:
            over_budget = state.toolbox.budget_refusal()
            if over_budget is not None:
                await self.store.hand_over(
                    state.case_id, f"{over_budget} The run was stopped."
                )
                return ToolResult(over_budget, ok=True, terminal=True)
        news = await self.catch_up(state)
        if not still_runnable(state.case):
            return ToolResult(TAKEN, ok=False)
        untriaged = 0
        if news is None:
            parties = [p.email for p in state.case.parties]
            untriaged = await self.store.count_untriaged_from(parties)
            if untriaged:
                untriaged = await self.wait_for_triage(parties)
                news = await self.catch_up(state)  # once triaged, the email is news
        if news is not None:
            state.queued_news.append(news)
            return ToolResult(STALE, ok=False)
        if untriaged:
            return ToolResult(TRIAGE_PENDING, ok=False)
        return None

    async def wait_for_triage(self, parties: list[str]) -> int:
        """Poll for up to `pending_wait_s` until no email from `parties` waits for triage; how many still wait."""
        untriaged, waited = 1, 0.0
        while untriaged and waited < self.timing.pending_wait_s:
            await asyncio.sleep(self.timing.pending_poll_s)
            waited += self.timing.pending_poll_s
            untriaged = await self.store.count_untriaged_from(parties)
        return untriaged


def cut(text: str, limit: int) -> str:
    """`text` on one line, at most `limit` characters (an ellipsis marks a cut)."""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def tool_args_summary(arguments: str) -> str:
    """A tool call's JSON arguments as short `key=value` pairs for the `tool` event."""
    try:
        parsed = json.loads(arguments) if arguments else {}
    except json.JSONDecodeError:
        return cut(arguments, ARGS_LIMIT)
    if not isinstance(parsed, dict):
        return cut(str(parsed), ARGS_LIMIT)
    pairs = [f"{key}={cut(str(value), VALUE_LIMIT)}" for key, value in parsed.items()]
    return cut(", ".join(pairs), ARGS_LIMIT)
