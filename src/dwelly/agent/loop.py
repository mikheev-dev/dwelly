"""`CaseAgent`: one run of the case agent, a bounded tool loop over `Toolbox` (D3, D11, D13, D20).

One run, top to bottom (`CaseAgent.run_case`)::

    prepare ── case not open/waiting ──────────────────────────────► RunResult(False)  give it back
       │  reconcile unfinished sends (D20): unknown → operator, not ready → RunResult(False)
       │  seen_upto := newest run-event, read under the case row lock
       │  StaffActions: operator's send_text / close done by code → RunResult(True) when that is all
       ▼
    for each of at most MAX_CALLS steps:
       case still ours? ── no ───────────────────────────────────► RunResult(False)
       Freshness.read_news      new emails/decisions/no_reply → appended to the conversation
       model_step               ModelClient.tools(CasePrompt, Toolbox.schemas()); call stored
       apply_tool_calls         for each tool call:
            gated tools (send_email, wait_for, hand_over, close)
               → Freshness.before_effect: refuse if news / person took the case / triage pending
            Toolbox.dispatch   → content rules (`Guards`) inside the tool, then the effect
            terminal tool ok → RunResult(True)
    out of steps → operator "agent did not finish"

The caller (`Dispatcher`) owns the claim: `finish_case(seen_upto)` after a finished run,
`release_claim` after an unfinished one or an exception.
"""

import logging
from dataclasses import dataclass
from typing import Any

from openai import ContentFilterFinishReasonError, LengthFinishReasonError
from openai.types.chat import ParsedChatCompletionMessage, ParsedFunctionToolCall

from dwelly.agent.freshness import STALE, Freshness
from dwelly.agent.prompt import CasePrompt
from dwelly.agent.run_state import RunResult, RunState, stop_for_operator
from dwelly.agent.staff import StaffActions
from dwelly.agent.toolbox import Toolbox
from dwelly.agent.tools import ToolResult
from dwelly.core.log import log_context
from dwelly.mail.api import MailboxApi
from dwelly.model.client import ModelClient, ModelError
from dwelly.store.records import CaseView
from dwelly.store.store import RUNNABLE_STATUSES, Store

logger = logging.getLogger(__name__)

PURPOSE = "case_agent"  # the `purpose` of the agent's model calls
MAX_CALLS = 8  # model calls in one run
# Replies the model gave that the SDK could not use (cut off, filtered): handled like a bad call.
UNUSABLE_REPLY = (ModelError, LengthFinishReasonError, ContentFilterFinishReasonError)

NO_TOOL = (
    "Call a tool. End the run with wait_for (waiting for a named person), "
    "hand_over (a person must decide) or close (nothing is left to do)."
)
BAD_CALL = "Your last reply could not be used (invalid tool arguments, or it was cut off). Call a tool with valid, short arguments."


@dataclass(frozen=True)
class AgentTiming:
    """How long a send waits for triage to catch up with a party's new email (seconds)."""

    pending_wait_s: float = 5.0
    pending_poll_s: float = 0.1


class CaseAgent:
    """Runs one case: `run(case_id, run_id)`. Built once; every run gets its own `Toolbox` and `RunState`."""

    def __init__(
        self,
        store: Store,
        api: MailboxApi,
        model: ModelClient,
        timing: AgentTiming | None = None,
    ) -> None:
        self.store = store
        self.api = api
        self.model = model
        timing = timing or AgentTiming()
        self.freshness = Freshness(store, timing.pending_wait_s, timing.pending_poll_s)
        self.staff = StaffActions(store)

    async def run(self, case_id: int, run_id: str) -> RunResult:
        """One run. Exceptions (model, database) reach the caller, which releases the claim."""
        with log_context(case_id=str(case_id), run_id=run_id):
            logger.info("agent: run starts")
            result = await self.run_case(case_id, run_id)
            logger.info("agent: run ends, finished=%s", result.finished)
            return result

    async def run_case(self, case_id: int, run_id: str) -> RunResult:
        prepared = await self.prepare(case_id, run_id)
        if isinstance(prepared, RunResult):
            return prepared
        state = prepared
        for step in range(1, MAX_CALLS + 1):
            if not await self.freshness.case_is_ours(state):
                logger.info("agent: a person has the case, stopping")
                return RunResult(False, state.seen_upto)
            await self.read_news(state)
            reply = await self.model_step(state, step)
            if reply is None:
                continue
            ended = await self.apply_tool_calls(state, reply)
            if ended is not None:
                return ended
        logger.warning("agent: no terminal tool after %d calls", MAX_CALLS)
        await stop_for_operator(self.store, state.case, "agent did not finish")
        return RunResult(True, state.seen_upto)

    # --- step 1: prepare ----------------------------------------------------------------------------

    async def prepare(self, case_id: int, run_id: str) -> RunState | RunResult:
        """Everything before the first model call; a RunResult when the run needs no model.

        Settles unfinished sends (D20), fixes `seen_upto` under the case row lock, and lets
        `StaffActions` do the operator's `send_text` / `close`. Then builds the first prompt
        (events are read before mail, so every event shown has its email).
        """
        case = await self.store.case(case_id)
        if case is None:
            raise LookupError(f"case {case_id} does not exist")
        if case.status not in RUNNABLE_STATUSES:  # a person has it, or it is closed
            return RunResult(False, 0)
        reconciled = await self.store.reconcile_sends(case_id)
        if reconciled.unknown:
            await stop_for_operator(
                self.store,
                case,
                "send outcome unknown: an earlier email may or may not have gone out",
            )
            return RunResult(True, await self.store.seen_upto_locked(case_id))
        if not reconciled.ready:
            logger.info("agent: sync is behind an earlier send, trying later")
            return RunResult(False, 0)
        seen_upto = await self.store.seen_upto_locked(case_id)
        toolbox = Toolbox(case_id, run_id, self.store, self.api)
        ended = await self.staff.carry_out(case, toolbox, seen_upto)
        if ended is not None:
            return ended
        case = await self.reload(case_id)
        events = await self.store.case_events(case_id)
        mail = await self.store.case_mail(case_id)
        return RunState(
            case=case,
            run_id=run_id,
            toolbox=toolbox,
            conversation=CasePrompt(case, mail, events).messages(),
            seen_upto=seen_upto,
            shown_events={e.seq for e in events},
        )

    async def reload(self, case_id: int) -> CaseView:
        case = await self.store.case(case_id)
        assert case is not None, f"case {case_id} vanished"
        return case

    # --- step 2: news and the model call -------------------------------------------------------------

    async def read_news(self, state: RunState) -> None:
        """Start of a step: whatever is new in the case goes into the conversation."""
        state.stale_step = False
        news = await self.freshness.read_news(state)
        if news:
            state.add_user(news)

    async def model_step(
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
        return reply

    # --- step 3: tool calls ----------------------------------------------------------------------------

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
            logger.info(
                "agent: %s -> ok=%s terminal=%s",
                call.function.name,
                result.ok,
                result.terminal,
            )
            state.add_tool_result(call.id, result.text)
            if result.terminal:
                return RunResult(result.ok, state.seen_upto)
        state.flush_news()
        return None

    async def run_tool(
        self, state: RunState, call: ParsedFunctionToolCall
    ) -> ToolResult:
        """Run one tool call. The rules, in order, for a gated tool (a send or a terminal tool):

        1. no tool at all once news was found in this step (the model must read it first);
        2. a send over the budget: the guard refuses it and the run ends in a hand-over;
        3. the freshness gate (`Freshness.before_effect`);
        4. `Toolbox.dispatch`, whose send path applies the content `Guards`.
        Lookups (find_contact, list_contractors, landlord_of, record_*) skip 2 and 3.
        """
        toolbox = state.toolbox
        if state.stale_step:
            return ToolResult(STALE, ok=False)
        if call.function.name not in Toolbox.GATED_TOOLS:
            return await toolbox.dispatch(call)
        if call.function.name in Toolbox.EFFECT_TOOLS and toolbox.sends_exhausted:
            refused = await toolbox.dispatch(call)
            await stop_for_operator(
                self.store, state.case, f"{refused.text} The run was stopped."
            )
            return ToolResult(refused.text, ok=True, terminal=True)
        refusal = await self.freshness.before_effect(state)
        if refusal is not None:
            return ToolResult(refusal, ok=False)
        return await toolbox.dispatch(call)
