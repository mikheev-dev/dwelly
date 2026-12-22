"""Mailbox polling: read from the saved cursor, store new mail once, never lose a message.

First stage of the flow; `webhook` only asks it to poll earlier (`poll_now`)."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import asyncpg

from dwelly.agent.prompt import strip_quoted
from dwelly.core.log import event, log_context, shorten
from dwelly.mail.api import ApiError, MailboxApi
from dwelly.mail.wire import parse_time
from dwelly.store.store import Store

logger = logging.getLogger(__name__)

Action = Literal["resync", "retry", "fatal"]


@dataclass(frozen=True)
class PollTiming:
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


def backoff_delay(failures: int, timing: PollTiming) -> float:
    """Delay after `failures` consecutive failures (from 1): doubles, capped. Pure."""
    return min(timing.backoff_base_s * 2 ** (failures - 1), timing.backoff_cap_s)


def decide_failure(
    error: ApiError, has_cursor: bool, failures: int, timing: PollTiming
) -> Decision:
    """What to do after a failed poll (`failures` counts consecutive ones, from 1). Pure."""
    if error.status in (401, 403):
        return Decision("fatal")
    if error.status == 422 and has_cursor:
        # The server no longer knows our cursor (e.g. a restarted mock): start over.
        return Decision("resync")
    return Decision("retry", backoff_delay(failures, timing))


class MailPoller:
    """Polls `MailboxApi` and stores new mail through `Store`, one `run()` per process.

    The cursor lives in the database, so a restart continues where it stopped. `poll_now()` makes the
    next poll start at once (for webhooks); a request made while a poll runs is kept, so the next
    poll starts without the pause. It also cuts a failure backoff short (one extra try, harmless).
    `fatal` is set when polling stopped for good.
    """

    def __init__(
        self, store: Store, api: MailboxApi, timing: PollTiming | None = None
    ) -> None:
        self.store = store
        self.api = api
        self.timing = timing or PollTiming()
        self.fatal: ApiError | None = None
        self.poll_requested = asyncio.Event()

    def poll_now(self) -> None:
        """Make the next poll start at once (cuts the current wait short)."""
        self.poll_requested.set()

    async def poll_once(self, cursor: str | None) -> list[str]:
        """One poll from `cursor` (the saved one); returns the ids of newly stored inbound mail.

        Messages and the new cursor are saved in one transaction: a crash re-reads, never skips.
        Raises `ApiError` or a database error; `run()` handles both.
        """
        started = datetime.now(UTC)
        messages, new_cursor = await self.api.list_messages(cursor)
        new_ids = await self.store.insert_messages(messages, new_cursor, started)
        by_id = {m.id: m for m in messages}
        for message_id in new_ids:
            message = by_id[message_id]
            with log_context(message_id=message_id):
                logger.info(
                    '%s: "%s"',
                    message.from_.name or message.from_.email,
                    shorten(message.subject),
                    extra=event(
                        "mail_in",
                        sim=parse_time(message.date),
                        body=strip_quoted(message.text),
                    ),
                )
        return new_ids

    async def run(self) -> None:
        """Poll until cancelled, or until the server rejects our key (then `fatal` is set).

        Other failures back off and retry forever.
        """
        failures = 0
        while True:
            try:
                cursor = await self.store.cursor()
                try:
                    await self.poll_once(cursor)
                except ApiError as error:
                    failures += 1
                    delay = await self.handle_api_error(
                        error, cursor is not None, failures
                    )
                    if delay is None:
                        return
                else:
                    failures = 0
                    delay = self.timing.interval_s
            except DB_ERRORS as error:  # also raised by the resync inside the handler
                failures += 1
                delay = backoff_delay(failures, self.timing)
                logger.warning(
                    "poller: database error (%s: %s), retry in %.1fs",
                    type(error).__name__,
                    error,
                    delay,
                )
            await self.wait_for_next_poll(delay)

    async def handle_api_error(
        self, error: ApiError, has_cursor: bool, failures: int
    ) -> float | None:
        """Apply `decide_failure`; return the pause before the next poll, None to stop."""
        decision = decide_failure(error, has_cursor, failures, self.timing)
        if decision.action == "fatal":
            self.fatal = error
            logger.error(
                "poller: the mailbox rejected the API key (%s); polling stopped", error
            )
            return None
        if decision.action == "resync":
            logger.warning(
                "poller: the server rejected our cursor (%s); re-syncing from the start",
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
                "poller: bad response (%s), retry in %.1fs, body: %s",
                error,
                delay_s,
                error.body,
            )
        else:
            logger.warning("poller: poll failed (%s), retry in %.1fs", error, delay_s)

    async def wait_for_next_poll(self, seconds: float) -> None:
        """Sleep up to `seconds`, or until `poll_now()` (also one made during the last poll)."""
        try:
            await asyncio.wait_for(self.poll_requested.wait(), seconds)
        except TimeoutError:
            pass
        self.poll_requested.clear()
