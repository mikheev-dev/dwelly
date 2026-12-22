"""`Dispatcher`: starts case agent runs, keeps the slots, and does the work that needs no model (D3, D10, D21).

Every poll it (1) starts the fixed acknowledgement to the reporter of each emergency (in the
background, so a slow send never stalls dispatch), (2) writes a `no_reply` event for each waiting
case whose awaited party stayed silent, (3) claims cases that need a run and starts them while a
slot is free. A run that raises costs its case one failure, kept in the database with a backoff
before the next try; the third failure in a row hands the case to the operator, so one bad case
can neither stop the others nor spin.
"""

import asyncio
import logging
import uuid
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any

import asyncpg

from dwelly.agent.loop import CaseAgent
from dwelly.agent.run_state import RunResult
from dwelly.agent.toolbox import Toolbox
from dwelly.core.log import log_context
from dwelly.mail.api import MailboxApi
from dwelly.policy import emergency_ack_text
from dwelly.store.records import CaseRun
from dwelly.store.store import ACK_PURPOSE, Store

logger = logging.getLogger(__name__)

MAX_FAILURES = 3  # failed runs in a row before the case goes to the operator


@dataclass(frozen=True)
class DispatcherTiming:
    """Poll interval (seconds), the slots and the failure backoff; tests use short values."""

    interval_s: float = 1.0
    slots: int = 4
    reserved: int = 1  # slots only urgent (and emergency) cases may take
    retry_backoff_s: tuple[float, ...] = (
        10.0,
        60.0,
    )  # real seconds before try 2, then 3
    ack_timeout_s: float = 30.0  # one acknowledgement, send included


class Dispatcher:
    """Polls the database; no wake signal (a production version would use a queue)."""

    def __init__(
        self,
        store: Store,
        api: MailboxApi,
        agent: CaseAgent,
        timing: DispatcherTiming | None = None,
    ) -> None:
        self.store = store
        self.api = api
        self.agent = agent
        self.timing = timing or DispatcherTiming()
        self.running: dict[str, asyncio.Task[None]] = {}  # run id -> its task
        self.acking: dict[
            int, asyncio.Task[None]
        ] = {}  # emergency case id -> its acknowledgement
        self.warned: set[int] = (
            set()
        )  # emergency cases already warned about (no email to answer)

    async def run(self) -> None:
        """Poll until cancelled; running cases are given back (claims released) on the way out."""
        try:
            while True:
                try:
                    await self.poll()
                except (
                    asyncpg.PostgresError,
                    asyncpg.InterfaceError,
                    OSError,
                ) as error:
                    logger.warning(
                        "dispatcher: database error (%s: %s)",
                        type(error).__name__,
                        error,
                    )
                except Exception:  # one bad poll must not end the dispatcher
                    logger.exception("dispatcher: poll failed")
                await asyncio.sleep(self.timing.interval_s)
        finally:
            tasks = [*self.running.values(), *self.acking.values()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def poll(self) -> None:
        """One pass: acknowledgements, silence, then fill the free slots."""
        await self.start_acknowledgements()
        await self.write_silence()
        await self.fill_slots()

    async def wait_idle(self) -> None:
        """Wait until the runs and acknowledgements started so far have ended (for tests)."""
        while self.running or self.acking:
            await asyncio.gather(
                *self.running.values(), *self.acking.values(), return_exceptions=True
            )

    # --- slots and runs ---------------------------------------------------------------------------

    async def fill_slots(self) -> None:
        """Claim cases by urgency and deadline while a slot is free; the last `reserved` slots are for urgent ones."""
        timing = self.timing
        while len(self.running) < timing.slots:
            urgent_only = len(self.running) >= timing.slots - timing.reserved
            run_id = f"run-{uuid.uuid4().hex[:12]}"
            case = await self.store.claim_case(run_id, urgent_only=urgent_only)
            if case is None:
                return
            self.running[run_id] = asyncio.create_task(self.run_case(case, run_id))

    async def run_case(self, case: CaseRun, run_id: str) -> None:
        """One run with its claim; its outcome is settled in `settle` (success) or `fail` (exception)."""
        with log_context(case_id=str(case.id), run_id=run_id):
            try:
                try:
                    result = await self.agent.run(case.id, run_id)
                except asyncio.CancelledError:
                    await self.store.release_claim(case.id, run_id)
                    raise
                except (
                    Exception
                ):  # the boundary of one case: logged with its traceback, never fatal
                    logger.exception("dispatcher: the run failed")
                    await self.guarded(self.fail(case, run_id), "recording the failure")
                else:
                    await self.guarded(
                        self.settle(case, run_id, result), "settling the run"
                    )
            finally:
                self.running.pop(run_id, None)

    async def settle(self, case: CaseRun, run_id: str, result: RunResult) -> None:
        """A run that ended normally: finished -> `finish_case`; postponed or taken -> `release_claim`.

        A database error here is not the run's fault, so it is not counted as a failure: the
        claim is released and the case is simply run again.
        """
        try:
            if result.finished:
                await self.store.finish_case(case.id, run_id, result.seen_upto)
            else:
                await self.store.release_claim(case.id, run_id)
        except Exception:
            await self.store.release_claim(case.id, run_id)
            raise

    async def fail(self, case: CaseRun, run_id: str) -> None:
        """Count a failed run: back off before the next try; the third in a row goes to the operator."""
        count = await self.store.count_run_failure(case.id)
        logger.warning("dispatcher: failure %d of %d", count, MAX_FAILURES)
        try:
            if count >= MAX_FAILURES:
                view = await self.store.case(case.id)
                await self.store.set_outcome(
                    case.id,
                    "needs_operator",
                    view.summary if view else "",
                    "agent failed",
                    "handover",
                    f"The agent failed {MAX_FAILURES} times in a row (see the log).",
                )
            else:
                backoff = self.timing.retry_backoff_s
                await self.store.delay_retry(
                    case.id, backoff[min(count, len(backoff)) - 1]
                )
        finally:
            await self.store.release_claim(case.id, run_id)

    async def guarded(self, work: Coroutine[Any, Any, None], what: str) -> None:
        """Run bookkeeping after a run; an error is logged, not raised (the claim is freed at the next start)."""
        try:
            await work
        except Exception:
            logger.exception("dispatcher: %s failed", what)

    # --- silence (D21) ----------------------------------------------------------------------------

    async def write_silence(self) -> None:
        """One `no_reply` event per silent awaited party and interval; the case then needs a run."""
        now = await self.store.sim_now()
        if now is None:
            return
        for case_id in await self.store.write_no_reply(now):
            logger.info("dispatcher: no reply on case %d", case_id)

    # --- the emergency acknowledgement (D10, product decision) --------------------------------------

    async def start_acknowledgements(self) -> None:
        """Start the acknowledgement of each emergency case that has none yet, in the background.

        Each runs on its own with a time limit, so a slow or failing send neither stalls the
        poll nor stops the other cases; it is tried again on a later poll.
        """
        for case_id in await self.store.emergency_cases_to_ack():
            if case_id not in self.acking:
                self.acking[case_id] = asyncio.create_task(
                    self.acknowledge_one(case_id)
                )

    async def acknowledge_one(self, case_id: int) -> None:
        """One case's acknowledgement with its time limit; every error is logged here."""
        with log_context(case_id=str(case_id)):
            try:
                async with asyncio.timeout(self.timing.ack_timeout_s):
                    await self.acknowledge(case_id)
            except TimeoutError:
                logger.warning("dispatcher: acknowledgement timed out, will look again")
            except Exception:
                logger.exception("dispatcher: acknowledgement failed")
            finally:
                self.acking.pop(case_id, None)

    async def acknowledge(self, case_id: int) -> None:
        """Settle an unfinished acknowledgement (D20), then send one if none went out.

        It goes to the first sender of the case, whoever that is: the text holds no private data.
        """
        reconciled = await self.store.reconcile_sends(case_id)
        if not reconciled.ready:
            return  # sync is behind: look again on a later poll
        if case_id not in await self.store.emergency_cases_to_ack():
            return  # the reconciliation found it was sent
        inbound = [
            m.message
            for m in await self.store.case_mail(case_id)
            if m.message.direction == "inbound"
        ]
        if not inbound:
            if case_id not in self.warned:
                self.warned.add(case_id)
                logger.warning(
                    "dispatcher: emergency case %d has no email to answer, no acknowledgement",
                    case_id,
                )
            return
        reporter = inbound[0]
        case = await self.store.case(case_id)
        assert case is not None, f"case {case_id} vanished"
        name = next(
            (
                p.name
                for p in case.parties
                if p.email == reporter.from_.email and p.name
            ),
            reporter.from_.name,
        )
        toolbox = Toolbox(case_id, f"ack-{case_id}", self.store, self.api)
        result = await toolbox.deliver(
            reporter.from_.email,
            emergency_ack_text(name),
            in_reply_to=reporter.id,
            extra={"purpose": ACK_PURPOSE},
        )
        logger.info("dispatcher: emergency acknowledgement: %s", result.text)
