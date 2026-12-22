"""Operator decisions the system carries out itself, with no model: `StaffActions`.

The cabinet writes `operator_decision` events. Two kinds need no judgement: `send_text` (send this
exact text to the chosen party) and `close`. Everything else (`instruction`, `approve`, `decline`)
is shown to the model as a staff instruction. A decision counts as carried out once an event
carries its `decision_seq` (the `send_started` of the email, or the `close` event).
"""

import logging

from dwelly.agent.run_state import RunResult, stop_for_operator
from dwelly.agent.toolbox import Toolbox
from dwelly.store.records import CaseView, StoredEvent
from dwelly.store.store import RUN_EVENT_KINDS, Store

logger = logging.getLogger(__name__)

# Operator decisions that the system carries out itself, with no model.
CODE_DECISIONS = ("send_text", "close")


def staff_actions(events: list[StoredEvent]) -> list[StoredEvent]:
    """The operator decisions the system carries out itself and has not yet, oldest first. Pure.

    `send_text` and `close`. One counts as carried out when an event has its `decision_seq`.
    A `close` is carried out only while it is the last run-event: anything that came after it
    (a new email) is for the model, which gets the decision as an instruction.
    """
    done = {e.data["decision_seq"] for e in events if "decision_seq" in e.data}
    last = max((e.seq for e in events if e.kind in RUN_EVENT_KINDS), default=0)
    return [
        e
        for e in events
        if e.kind == "operator_decision"
        and e.data.get("kind") in CODE_DECISIONS
        and e.seq not in done
        and (e.data["kind"] != "close" or e.seq == last)
    ]


class StaffActions:
    """Carries out the pending `send_text` and `close` decisions at the start of a run."""

    def __init__(self, store: Store) -> None:
        self.store = store

    async def carry_out(
        self, case: CaseView, toolbox: Toolbox, seen_upto: int
    ) -> RunResult | None:
        """Do what the operator decided; a RunResult when that ends the run, None when the model has work too.

        The run ends here (closed, waiting, or handed over after a problem) when the last
        run-event is a decision that was carried out; otherwise there is more for the model to read.
        """
        events = await self.store.case_events(case.id)
        actions = staff_actions(events)
        if not actions:
            return None
        recipient = ""
        for action in actions:
            if action.data["kind"] == "close":
                await self.close(case, action)
                return RunResult(True, seen_upto)
            sent_to = await self.send_text(case, toolbox, action)
            if sent_to is None:
                return RunResult(True, seen_upto)  # handed over: nothing sent
            recipient = sent_to
        last = max(e.seq for e in events if e.kind in RUN_EVENT_KINDS)
        if actions[-1].seq != last:
            return None
        await self.store.set_outcome(
            case.id,
            "waiting",
            case.summary,
            f"{recipient}: a reply to the staff message",
            "wait",
            f"Staff text sent to {recipient}",
            waiting_party=recipient,
        )
        return RunResult(True, seen_upto)

    async def close(self, case: CaseView, action: StoredEvent) -> None:
        """Close the case; the `close` event carries the decision's seq."""
        await self.store.set_outcome(
            case.id,
            "closed",
            case.summary,
            None,
            "close",
            action.text or "Closed by the operator",
            {"decision_seq": action.seq},
        )
        logger.info("agent: closed by the operator's decision %d", action.seq)

    async def send_text(
        self, case: CaseView, toolbox: Toolbox, action: StoredEvent
    ) -> str | None:
        """Send a `send_text` decision verbatim to its `to`; that address, or None after a hand-over.

        `to` must be a party of the case (the cabinet offers only those; this is checked again
        here). The content guards are skipped on purpose: it is staff's own text. The email goes
        into the thread of the party's latest email when there is one, else a new thread.
        """
        to = str(action.data.get("to") or "")
        if to.lower() not in {p.email.lower() for p in case.parties}:
            await stop_for_operator(
                self.store,
                case,
                f"your text was not sent: {to or 'no recipient'} is not a party of the case (the recipient must be one)",
            )
            return None
        theirs = [
            m.message
            for m in await self.store.case_mail(case.id)
            if m.message.direction == "inbound"
            and m.message.from_.email.lower() == to.lower()
        ]
        result = await toolbox.deliver(
            to,
            action.text,
            in_reply_to=theirs[-1].id if theirs else None,
            subject=None if theirs else case.title,
            extra={"decision_seq": action.seq, "purpose": "staff_text"},
        )
        if not result.ok:
            await stop_for_operator(
                self.store, case, f"your text was not sent: {result.text}"
            )
            return None
        return to
