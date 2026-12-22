"""`EmergencyAcks`: the fixed acknowledgement to the reporter of every emergency (D10, product decision).

Sent by code, no model: received, a member of staff is on it, what to do if anyone is in danger
(`policy.emergency_ack_text`). It goes to the first sender of the case, whoever that is: the text
holds no private data. Each acknowledgement runs as its own background task with a time limit, so
a slow or failing send neither stalls the dispatcher's poll nor stops the other cases; it is tried
again on a later poll until `Store.emergency_cases_to_ack` no longer lists the case.
"""

import asyncio
import logging

from dwelly.agent.outbox import Outbox, inbound_mail
from dwelly.core.log import event, log_context
from dwelly.policy import emergency_ack_text
from dwelly.store.records import Party
from dwelly.store.store import ACK_PURPOSE, Store

logger = logging.getLogger(__name__)


class EmergencyAcks:
    """Starts and tracks the acknowledgement tasks; `Dispatcher` calls `start_due` every poll."""

    def __init__(self, store: Store, outbox: Outbox, timeout_s: float) -> None:
        self.store = store
        self.outbox = outbox
        self.timeout_s = timeout_s
        self.tasks: dict[int, asyncio.Task[None]] = {}  # emergency case id -> its task
        # cases already logged as having no email (logged once each)
        self.warned_no_email: set[int] = set()

    async def start_due(self) -> None:
        """Start a task for each emergency case that needs an acknowledgement and has none running."""
        for case_id in await self.store.emergency_cases_to_ack():
            if case_id not in self.tasks:
                self.tasks[case_id] = asyncio.create_task(
                    self.ack_with_timeout(case_id)
                )

    async def ack_with_timeout(self, case_id: int) -> None:
        """One case's acknowledgement with its time limit; every error is logged here, never raised."""
        with log_context(case_id=str(case_id)):
            try:
                async with asyncio.timeout(self.timeout_s):
                    await self.send_ack(case_id)
            except TimeoutError:
                logger.warning("acks: acknowledgement timed out, will look again")
            except Exception:
                logger.exception("acks: acknowledgement failed")
            finally:
                self.tasks.pop(case_id, None)

    async def send_ack(self, case_id: int) -> None:
        """Settle an unfinished acknowledgement (D20), then send one if none went out."""
        reconciled = await self.store.reconcile_sends(case_id)
        if not reconciled.ready:
            return  # sync is behind: look again on a later poll
        if not await self.store.ack_still_due(case_id):
            return  # the reconciliation found it was sent
        case = await self.store.case(case_id)
        assert case is not None, f"case {case_id} vanished"
        inbound = inbound_mail(await self.store.case_mail(case_id))
        if not inbound:
            if case_id not in self.warned_no_email:
                self.warned_no_email.add(case_id)
                logger.warning(
                    "acks: emergency case %d has no email to answer, no acknowledgement",
                    case_id,
                )
            return
        reporter = inbound[0]
        party = next(
            (p for p in case.parties if p.email == reporter.from_.email),
            Party(reporter.from_.email),
        )
        result = await self.outbox.send(
            case_id,
            party,
            emergency_ack_text(party.name or reporter.from_.name),
            in_reply_to=reporter.id,
            extra={"purpose": ACK_PURPOSE},
        )
        who = party.name or reporter.from_.name or party.email
        if result.sent:
            logger.info(
                "%s: acknowledgement sent", who, extra=event("emergency", case=case_id)
            )
        else:
            logger.warning(
                "acks: emergency acknowledgement to %s: %s", who, result.text
            )
