"""Mailbox sync: poll the cursor, store new mail once, never lose a message."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import asyncpg

from dwelly.core.log import log_context
from dwelly.mail.api import ApiError, MailboxApi
from dwelly.store.store import Store

logger = logging.getLogger(__name__)

Action = Literal["resync", "retry", "fatal"]


@dataclass(frozen=True)
class SyncTiming:
    """Poll interval and failure backoff (seconds); tests use short values."""

    interval_s: float = 2.0
    backoff_base_s: float = 2.0
    backoff_cap_s: float = 30.0


@dataclass(frozen=True)
class Decision:
    """What `decide_failure` chose; `delay_s` is the pause before the next poll."""

    action: Action
    delay_s: float = 0


# Database trouble that may pass: log it, back off, try again.
DB_ERRORS = (asyncpg.PostgresError, asyncpg.InterfaceError, OSError)


def backoff_delay(failures: int, timing: SyncTiming) -> float:
    """Delay after `failures` consecutive failures (from 1): doubles, capped. Pure."""
    return min(timing.backoff_base_s * 2 ** (failures - 1), timing.backoff_cap_s)


def decide_failure(
    error: ApiError, has_cursor: bool, failures: int, timing: SyncTiming
) -> Decision:
    """What to do after a failed poll (`failures` counts consecutive ones, from 1). Pure."""
    if error.status in (401, 403):
        return Decision("fatal")
    if error.status == 422 and has_cursor:
        # The server no longer knows our cursor (e.g. a restarted mock): start over.
        return Decision("resync")
    return Decision("retry", backoff_delay(failures, timing))


class MailboxSync:
    """Polls `MailboxApi` and stores new mail through `Store`, one `run()` per process.

    The cursor lives in the database, so a restart continues where it stopped. `wake()` makes the
    next poll start at once (for webhooks, phase 9). `fatal` is set when polling stopped for good.
    """

    def __init__(
        self, store: Store, api: MailboxApi, timing: SyncTiming | None = None
    ) -> None:
        self.store = store
        self.api = api
        self.timing = timing or SyncTiming()
        self.fatal: ApiError | None = None
        self.woken = asyncio.Event()
        self.cursor_used: str | None = None

    def wake(self) -> None:
        """Cut the current pause short."""
        self.woken.set()

    async def sync_once(self) -> list[str]:
        """One poll from the saved cursor; returns the ids of newly stored inbound mail.

        Messages and the new cursor are saved in one transaction: a crash re-reads, never skips.
        Raises `ApiError` or a database error; `run()` handles both.
        """
        self.cursor_used = await self.store.cursor()
        started = datetime.now(UTC)
        messages, cursor = await self.api.list_messages(self.cursor_used)
        new_ids = await self.store.insert_messages(messages, cursor, started)
        for message_id in new_ids:
            with log_context(message_id=message_id):
                logger.info("sync stored new inbound message")
        return new_ids

    async def run(self) -> None:
        """Poll until cancelled, or until the server rejects our key (then `fatal` is set).

        Other failures back off and retry forever.
        """
        failures = 0
        while True:
            try:
                try:
                    await self.sync_once()
                except ApiError as error:
                    failures += 1
                    delay = await self.handle_api_error(error, failures)
                    if delay is None:
                        return
                else:
                    failures = 0
                    delay = self.timing.interval_s
            except DB_ERRORS as error:  # also raised by the resync inside the handler
                failures += 1
                delay = backoff_delay(failures, self.timing)
                logger.warning(
                    "sync: database error (%s: %s), retry in %.1fs",
                    type(error).__name__,
                    error,
                    delay,
                )
            await self.pause(delay)

    async def handle_api_error(self, error: ApiError, failures: int) -> float | None:
        """Apply `decide_failure`; return the pause before the next poll, None to stop."""
        decision = decide_failure(
            error, self.cursor_used is not None, failures, self.timing
        )
        if decision.action == "fatal":
            self.fatal = error
            logger.error(
                "sync: the mailbox rejected the API key (%s); polling stopped", error
            )
            return None
        if decision.action == "resync":
            logger.warning(
                "sync: the server rejected our cursor (%s); re-syncing from the start",
                error,
            )
            await self.store.reset_cursor()
        else:
            self.log_retry(error, decision.delay_s)
        return decision.delay_s

    def log_retry(self, error: ApiError, delay_s: float) -> None:
        """Log a failed poll; a malformed body is logged with its text, as it needs a look."""
        if error.code == "bad_response":
            logger.warning(
                "sync: bad response (%s), retry in %.1fs, body: %s",
                error,
                delay_s,
                error.body,
            )
        else:
            logger.warning("sync: poll failed (%s), retry in %.1fs", error, delay_s)

    async def pause(self, seconds: float) -> None:
        """Sleep up to `seconds`, or until `wake()`."""
        try:
            await asyncio.wait_for(self.woken.wait(), seconds)
        except TimeoutError:
            pass
        self.woken.clear()
