"""Wiring of the agent service: settings, store, mailbox client and the sync loop.

`dwelly.main()` calls `serve()`, which runs one `Service` until SIGINT or SIGTERM.
"""

import asyncio
import logging
import signal

from dwelly.api import MailboxApi
from dwelly.config import Settings
from dwelly.store import Store
from dwelly.sync import MailboxSync, SyncTiming

logger = logging.getLogger(__name__)


class Service:
    """The agent process: owns the Postgres pool and the HTTP session for its whole life.

    `run()` ends by cancellation and closes both. `schema` and `timing` are for tests.
    """

    def __init__(
        self,
        settings: Settings,
        schema: str | None = None,
        timing: SyncTiming | None = None,
    ) -> None:
        self.settings = settings
        self.schema = schema
        self.timing = timing or SyncTiming()
        self.sync: MailboxSync | None = None

    async def run(self) -> None:
        """Open the store, release stale claims, start polling; stays up until cancelled."""
        store = await Store.open(
            self.settings.database_url.get_secret_value(), schema=self.schema
        )
        try:
            # Only this process works on cases: claims left by a dead one are stale.
            released = await store.release_all_claims()
            logger.info("agent start: released %d claim(s)", released)
            async with MailboxApi(
                self.settings.base_url, self.settings.api_key.get_secret_value()
            ) as api:
                self.sync = MailboxSync(store, api, self.timing)
                logger.info("agent running, polling %s", self.settings.base_url)
                await self.sync.run()
                # Polling stopped for good (the reason is logged). Stay up, as the cabinet
                # (phase 6) will show it; wait for the shutdown signal.
                await asyncio.Event().wait()
        finally:
            await store.close()
            logger.info("agent stopped")


async def serve(settings: Settings) -> None:
    """Run the service until SIGINT or SIGTERM, then shut down cleanly."""
    task = asyncio.current_task()
    assert task is not None
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, task.cancel)
    try:
        await Service(settings).run()
    except asyncio.CancelledError:
        pass
