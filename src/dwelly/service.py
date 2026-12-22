"""Wiring of the agent service: settings, store, mailbox client, the sync loop and triage.

`dwelly.main()` calls `serve()`, which runs one `Service` until SIGINT or SIGTERM.
"""

import asyncio
import logging
import signal

from dwelly.core.config import Settings
from dwelly.mail.api import MailboxApi
from dwelly.mail.sync import MailboxSync, SyncTiming
from dwelly.model.client import ModelClient
from dwelly.store.store import Store
from dwelly.triage.worker import Triage, TriageTiming

logger = logging.getLogger(__name__)


class Service:
    """The agent process: owns the Postgres pool and the HTTP session for its whole life.

    `run()` ends by cancellation and closes both. `schema`, `timing`, `model` and
    `triage_timing` are for tests (`model` replaces the `ModelClient` built from the settings).
    """

    def __init__(
        self,
        settings: Settings,
        schema: str | None = None,
        timing: SyncTiming | None = None,
        model: ModelClient | None = None,
        triage_timing: TriageTiming | None = None,
    ) -> None:
        self.settings = settings
        self.schema = schema
        self.timing = timing or SyncTiming()
        self.model = model
        self.triage_timing = triage_timing
        self.sync: MailboxSync | None = None
        self.triage: Triage | None = None

    async def run(self) -> None:
        """Open the store, release stale claims, start polling; stays up until cancelled."""
        store = await Store.open(
            self.settings.database_url.get_secret_value(), schema=self.schema
        )
        try:
            # Only this process works on cases: claims left by a dead one are stale.
            released = await store.release_all_claims()
            logger.info("agent start: released %d claim(s)", released)
            model = self.model or ModelClient(
                self.settings.base_url,
                self.settings.api_key.get_secret_value(),
                self.settings.triage_model,
            )
            try:
                async with MailboxApi(
                    self.settings.base_url, self.settings.api_key.get_secret_value()
                ) as api:
                    self.sync = MailboxSync(store, api, self.timing)
                    self.triage = Triage(store, api, model, self.triage_timing)
                    logger.info(
                        "agent running, polling %s, triage model %s",
                        self.settings.base_url,
                        self.settings.triage_model,
                    )
                    # Triage keeps running when polling stopped for good (the reason is
                    # logged); the cabinet (phase 6) will show it.
                    async with asyncio.TaskGroup() as group:
                        group.create_task(self.sync.run())
                        group.create_task(self.triage.run())
            finally:
                if self.model is None:  # the one we built
                    await model.aclose()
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
