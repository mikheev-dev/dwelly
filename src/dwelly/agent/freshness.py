"""Freshness of a run (D11): pull what is new in the case, and gate every action on it.

A model call cannot be interrupted and a POST cannot be taken back, so the run looks at the
database between steps (`read_news`) and refuses an action when it would be based on old facts
(`before_effect`). This is the only place that decides that; the content rules (who may get what)
are `Guards`, applied inside `Toolbox` when a tool runs.
"""

import asyncio
import logging

from dwelly.agent.prompt import CasePrompt
from dwelly.agent.run_state import RunState
from dwelly.store.records import CaseMail, CaseView
from dwelly.store.store import RUNNABLE_STATUSES, Store

logger = logging.getLogger(__name__)

STALE = (
    "Refused: new information arrived while you were working (it follows below). "
    "Nothing was done; re-plan with it and call the tools again."
)
TRIAGE_PENDING = (
    "Refused: an email from someone in this case is still waiting for triage (sorting). "
    "Nothing was done; call wait_for or try again with the next step."
)
TAKEN = "Refused: a person has taken this case. Nothing was done; stop now."


class Freshness:
    """Reads what happened in a case since the run last looked, and gates actions on it."""

    def __init__(
        self, store: Store, pending_wait_s: float, pending_poll_s: float
    ) -> None:
        self.store = store
        self.pending_wait_s = pending_wait_s
        self.pending_poll_s = pending_poll_s

    async def case_is_ours(self, state: RunState) -> bool:
        """True while the case is open or waiting; a person (`manual`, `needs_operator`) ends the run."""
        return await self.store.case_status(state.case_id) in RUNNABLE_STATUSES

    async def read_news(self, state: RunState) -> str | None:
        """New run-events as prompt text, or None. Moves `state.seen_upto` up to the newest one.

        Events already in the conversation (committed while the first prompt was built) move
        `seen_upto` but are not shown again.
        """
        events = await self.store.run_events_after(state.case_id, state.seen_upto)
        if not events:
            return None
        state.seen_upto = events[-1].seq
        fresh = [e for e in events if e.seq not in state.shown_events]
        state.shown_events.update(e.seq for e in events)
        if not fresh:
            return None
        mail: list[CaseMail] = []
        for event in fresh:
            message_id = event.data.get("message_id") if event.kind == "email" else None
            message = (
                await self.store.case_message(state.case_id, message_id)
                if message_id
                else None
            )
            if message is not None:
                suspicious, reason = await self.store.suspicion(message.id)
                mail.append(CaseMail(message, suspicious, reason))
        state.case = await self.reload_case(state)
        logger.info("agent: news: %s", [e.kind for e in fresh])
        return CasePrompt(state.case, mail, fresh).news()

    async def reload_case(self, state: RunState) -> CaseView:
        """The case as it is now (parties and status change while a run works)."""
        case = await self.store.case(state.case_id)
        assert case is not None, f"case {state.case_id} vanished"
        return case

    async def before_effect(self, state: RunState) -> str | None:
        """The gate every send and every terminal tool passes: a refusal text, or None to go ahead.

        Refuses when (1) news was already found in this step, (2) the case is no longer ours
        (a person took it, or triage handed it over), (3) news arrived since the last look, or
        (4) an email from a party is still waiting for triage after `pending_wait_s`. News found
        is queued for the conversation (after this step's tool results).
        """
        if state.stale_step:
            return STALE
        if not await self.case_is_ours(state):
            return TAKEN
        state.case = await self.reload_case(state)
        parties = [p.email for p in state.case.parties]
        waited = 0.0
        while await self.store.untriaged_from(parties) and waited < self.pending_wait_s:
            await asyncio.sleep(self.pending_poll_s)
            waited += self.pending_poll_s
        news = await self.read_news(state)
        if news:
            state.news_after_tools.append(news)
            state.stale_step = True
            return STALE
        if await self.store.untriaged_from(parties):
            return TRIAGE_PENDING
        return None
