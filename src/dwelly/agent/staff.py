"""Operator decisions the system carries out itself, with no model: `StaffDecisions`.

The cabinet writes `operator_decision` events. Two kinds need no judgement: `send_text` (send this
exact text to the chosen party) and `close`. Everything else (`instruction`, `approve`, `decline`)
is shown to the model as a staff instruction. A decision counts as carried out once an event
carries its `decision_seq` (the `send_started` of the email, or the `close` event).
"""

import logging

from dwelly.agent.outbox import Outbox, inbound_mail
from dwelly.core.log import event
from dwelly.store.records import RunSnapshot, StoredEvent
from dwelly.store.store import RUN_EVENT_KINDS, Store

logger = logging.getLogger(__name__)

# Operator decisions that the system carries out itself, with no model.
CODE_DECISIONS = ("send_text", "close")


def pending_code_decisions(events: list[StoredEvent]) -> list[StoredEvent]:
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


class StaffDecisions:
    """Carries out the pending `send_text` and `close` decisions at the start of a run.

    Staff text goes out through `Outbox` as it is: no content guards (it is staff's own text) and
    no part of the model's send budget.
    """

    def __init__(self, store: Store, outbox: Outbox) -> None:
        self.store = store
        self.outbox = outbox

    async def carry_out_decisions(
        self, snapshot: RunSnapshot, decisions: list[StoredEvent]
    ) -> bool:
        """Do what the operator decided, oldest first. True when that ends the run, False when the model has work too.

        The run ends here (closed, waiting for the recipient, or handed over after a problem) when
        the last run-event is a decision just carried out; otherwise there is more for the model to read.
        """
        recipient = ""
        for decision in decisions:
            if decision.data["kind"] == "close":
                await self.close(snapshot, decision)
                return True
            sent_to = await self.send_staff_text(snapshot, decision)
            if sent_to is None:
                return True  # handed over: nothing sent
            recipient = sent_to
        if decisions[-1].seq != snapshot.seen_upto:
            return False
        await self.store.end_run(
            snapshot.case.id,
            status="waiting",
            waiting_for=f"{recipient}: a reply to the staff message",
            event="wait",
            text=f"Staff text sent to {recipient}",
            waiting_party=recipient,
        )
        return True

    async def close(self, snapshot: RunSnapshot, decision: StoredEvent) -> None:
        """Close the case; the `close` event carries the decision's seq."""
        await self.store.end_run(
            snapshot.case.id,
            status="closed",
            event="close",
            text=decision.text or "Closed by the operator",
            data={"decision_seq": decision.seq},
        )
        logger.info(
            "closed the case as decided", extra=event("operator", case=snapshot.case.id)
        )

    async def send_staff_text(
        self, snapshot: RunSnapshot, decision: StoredEvent
    ) -> str | None:
        """Send a `send_text` decision verbatim to its `to`; that address, or None after a hand-over.

        `to` must be a party of the case (the cabinet offers only those; this is checked again
        here). The email goes into the thread of the party's latest email when there is one, else
        a new thread with the case title as subject.
        """
        case = snapshot.case
        to = str(decision.data.get("to") or "")
        party = next((p for p in case.parties if p.email.lower() == to.lower()), None)
        if party is None:
            await self.store.hand_over(
                case.id,
                f"your text was not sent: {to or 'no recipient'} is not a party of the case (the recipient must be one)",
            )
            return None
        theirs = inbound_mail(snapshot.mail, sender=to)
        result = await self.outbox.send(
            case.id,
            party,
            decision.text,
            in_reply_to=theirs[-1].id if theirs else None,
            subject=None if theirs else case.title,
            extra={"decision_seq": decision.seq, "purpose": "staff_text"},
        )
        if not result.sent:
            await self.store.hand_over(
                case.id, f"your text was not sent: {result.text}"
            )
            return None
        return to
