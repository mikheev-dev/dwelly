"""`Dispatcher`: starts case agent runs, keeps the slots, and does the work that needs no model (D3, D10, D21).

One poll, in this order (`Dispatcher.poll`):

1. `EmergencyAcks.start_due`: the fixed acknowledgement to each emergency's reporter (background tasks);
2. `write_no_reply_events`: a waiting case whose awaited party stayed silent gets a `no_reply` event (D21);
3. `claim_and_start_runs`: claim cases that need a run while a slot is free, each run a background task.

The claim (`Store.claim_case`) is released in exactly one place per run (`run_claimed_case`):
`after_run` (handled → `finish_case`, else `release_claim`), `after_failure` (always `release_claim`),
or on cancel. A run that raises costs its case one failure, kept in the database with a backoff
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

from dwelly.agent.acks import EmergencyAcks
from dwelly.agent.loop import CaseAgent, RunResult
from dwelly.agent.outbox import Outbox
from dwelly.core.log import event, log_context
from dwelly.mail.api import MailboxApi
from dwelly.store.store import Store

logger = logging.getLogger(__name__)

MAX_FAILURES = 3  # failed runs in a row before the case goes to the operator


@dataclass(frozen=True)
class DispatcherTiming:
    """Poll interval (seconds), the slots and the failure backoff; tests use short values."""

    interval_s: float = 1.0
    slots: int = 4
    reserved: int = 1  # slots only urgent (and emergency) cases may take
    # real seconds before try 2, then 3
    retry_backoff_s: tuple[float, ...] = (10.0, 60.0)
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
        self.agent = agent
        self.timing = timing or DispatcherTiming()
        self.acks = EmergencyAcks(store, Outbox(store, api), self.timing.ack_timeout_s)
        self.running: dict[str, asyncio.Task[None]] = {}  # run id -> its task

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
            tasks = [*self.running.values(), *self.acks.tasks.values()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def poll(self) -> None:
        """One pass, in this order; runs and acknowledgements continue as background tasks."""
        await self.acks.start_due()
        await self.write_no_reply_events()
        await self.claim_and_start_runs()

    async def wait_idle(self) -> None:
        """Wait until the runs and acknowledgements started so far have ended (for tests)."""
        while self.running or self.acks.tasks:
            await asyncio.gather(
                *self.running.values(),
                *self.acks.tasks.values(),
                return_exceptions=True,
            )

    # --- silence (D21) ----------------------------------------------------------------------------

    async def write_no_reply_events(self) -> None:
        """One `no_reply` event per silent awaited party and interval; the case then needs a run."""
        now = await self.store.sim_now()
        if now is None:
            return
        for case_id in await self.store.write_due_no_reply_events(now):
            logger.info(
                "an awaited reply is overdue, the case runs again",
                extra=event("no_reply", case=case_id),
            )

    # --- slots and runs ---------------------------------------------------------------------------

    async def claim_and_start_runs(self) -> None:
        """Claim cases by urgency and deadline while a slot is free; the last `reserved` slots are for urgent ones."""
        timing = self.timing
        while len(self.running) < timing.slots:
            urgent_only = len(self.running) >= timing.slots - timing.reserved
            run_id = f"run-{uuid.uuid4().hex[:12]}"
            case_id = await self.store.claim_case(run_id, urgent_only=urgent_only)
            if case_id is None:
                return
            self.running[run_id] = asyncio.create_task(
                self.run_claimed_case(case_id, run_id)
            )

    async def run_claimed_case(self, case_id: int, run_id: str) -> None:
        """One run of a claimed case; the claim is released on every way out.

        Cancelled → release and re-raise. The run raised → `after_failure`. Ended → `after_run`.
        Errors in that bookkeeping are logged, not raised (a restart frees every claim).
        """
        with log_context(case_id=str(case_id), run_id=run_id):
            try:
                result = await self.agent.run(case_id, run_id)
            except asyncio.CancelledError:
                await self.store.release_claim(case_id, run_id)
                raise
            except (
                Exception
            ):  # the boundary of one case: logged with its traceback, never fatal
                logger.exception("dispatcher: the run failed")
                await self.log_errors(self.after_failure(case_id, run_id))
            else:
                await self.log_errors(self.after_run(case_id, run_id, result))
            finally:
                self.running.pop(run_id, None)

    async def after_run(self, case_id: int, run_id: str, result: RunResult) -> None:
        """A run that ended normally: handled → `finish_case`; postponed or taken → `release_claim`.

        A database error here is not the run's fault, so it is not counted as a failure: the
        claim is released and the case is simply run again.
        """
        try:
            if result.handled:
                await self.store.finish_case(case_id, run_id, result.seen_upto)
            else:
                await self.store.release_claim(case_id, run_id)
        except Exception:
            await self.store.release_claim(case_id, run_id)
            raise

    async def after_failure(self, case_id: int, run_id: str) -> None:
        """Count a failed run: back off before the next try; the third in a row goes to the operator."""
        try:
            count = await self.store.count_run_failure(case_id)
            logger.warning("dispatcher: failure %d of %d", count, MAX_FAILURES)
            if count >= MAX_FAILURES:
                await self.store.hand_over(
                    case_id,
                    "agent failed",
                    text=f"The agent failed {MAX_FAILURES} times in a row (see the log).",
                )
            else:
                backoff = self.timing.retry_backoff_s
                await self.store.delay_retry(
                    case_id, backoff[min(count, len(backoff)) - 1]
                )
        finally:
            await self.store.release_claim(case_id, run_id)

    async def log_errors(self, work: Coroutine[Any, Any, None]) -> None:
        """Run bookkeeping after a run; an error is logged, not raised."""
        try:
            await work
        except Exception:
            logger.exception("dispatcher: bookkeeping after the run failed")
