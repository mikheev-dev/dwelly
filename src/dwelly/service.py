"""Wiring of the agent service: settings, store, mailbox client, sync loop, webhook route, triage, dispatcher.

`dwelly.main()` calls `serve()`, which runs one `Service` until SIGINT or SIGTERM.
"""

import asyncio
import logging
import signal

from dwelly.agent.dispatcher import Dispatcher, DispatcherTiming
from dwelly.agent.judge import ContractorJudge
from dwelly.agent.loop import AgentTiming, CaseAgent
from dwelly.core.config import Settings
from dwelly.mail.api import MailboxApi
from dwelly.mail.sync import MailboxSync, SyncTiming
from dwelly.mail.webhook import (
    WebhookReceiver,
    discover_tunnel_url,
    register_webhook,
)
from dwelly.model.client import ModelClient
from dwelly.store.store import Store
from dwelly.triage.worker import Triage, TriageTiming

logger = logging.getLogger(__name__)


class Service:
    """The agent process: owns the Postgres pool and the HTTP session for its whole life.

    `run()` ends by cancellation and closes both. The other arguments are for tests: `model`
    replaces the triage `ModelClient` built from the settings and `case_model` the case agent's.
    When a test gives `model` but no `case_model` no dispatcher runs (sync and triage only). The
    contractor judge (`JUDGE_MODEL`) is built only with the case model from the settings, so a test's
    scripted case model runs without one.
    """

    def __init__(
        self,
        settings: Settings,
        schema: str | None = None,
        timing: SyncTiming | None = None,
        model: ModelClient | None = None,
        triage_timing: TriageTiming | None = None,
        case_model: ModelClient | None = None,
        dispatcher_timing: DispatcherTiming | None = None,
        agent_timing: AgentTiming | None = None,
    ) -> None:
        self.settings = settings
        self.schema = schema
        self.timing = timing or SyncTiming()
        self.model = model
        self.triage_timing = triage_timing
        self.case_model = case_model
        self.dispatcher_timing = dispatcher_timing
        self.agent_timing = agent_timing
        self.sync: MailboxSync | None = None
        self.triage: Triage | None = None
        self.dispatcher: Dispatcher | None = None
        self.receiver: WebhookReceiver | None = None

    async def run(self) -> None:
        """Open the store, release stale claims, start polling; stays up until cancelled."""
        store = await Store.open(
            self.settings.database_url.get_secret_value(), schema=self.schema
        )
        try:
            # Only this process works on cases: claims left by a dead one are stale.
            released = await store.release_all_claims()
            logger.info("agent start: released %d claim(s)", released)
            api_key = self.settings.api_key.get_secret_value()
            own: list[ModelClient] = []  # the clients built here, closed on the way out
            model = self.model
            if model is None:
                model = ModelClient(
                    self.settings.base_url, api_key, self.settings.triage_model
                )
                own.append(model)
            case_model = self.case_model
            judge: ContractorJudge | None = None
            if case_model is None and self.model is None:
                case_model = ModelClient(
                    self.settings.base_url, api_key, self.settings.case_model
                )
                judge_model = ModelClient(
                    self.settings.base_url, api_key, self.settings.judge_model
                )
                own += [case_model, judge_model]
                judge = ContractorJudge(judge_model)
            try:
                async with MailboxApi(self.settings.base_url, api_key) as api:
                    self.sync = MailboxSync(store, api, self.timing)
                    self.triage = Triage(store, api, model, self.triage_timing)
                    logger.info(
                        "agent running, polling %s, triage model %s, case model %s",
                        self.settings.base_url,
                        self.settings.triage_model,
                        self.settings.case_model if case_model else "(none)",
                    )
                    # Triage and the dispatcher keep running when polling stopped for good (the
                    # reason is logged); the cabinet shows it.
                    async with asyncio.TaskGroup() as group:
                        group.create_task(self.sync.run())
                        group.create_task(self.serve_webhook(api, self.sync))
                        group.create_task(self.triage.run())
                        if case_model is not None:
                            agent = CaseAgent(
                                store, api, case_model, self.agent_timing, judge
                            )
                            self.dispatcher = Dispatcher(
                                store, api, agent, self.dispatcher_timing
                            )
                            group.create_task(self.dispatcher.run())
            finally:
                for client in own:
                    await client.aclose()
        finally:
            await store.close()
            logger.info("agent stopped")

    async def serve_webhook(self, api: MailboxApi, sync: MailboxSync) -> None:
        """Webhooks as a speed-up: route up first, then register; stays up until cancelled.

        Without `WEBHOOK_URL` (or a tunnel to discover), or when the port cannot be bound, the agent polls alone (a warning).
        Registration problems are handled (and logged) by `register_webhook`; none stops the agent.
        """
        url = self.settings.webhook_url
        if url is None and self.settings.tunnel_metrics_url:
            url = await discover_tunnel_url(self.settings.tunnel_metrics_url)
        if url is None:
            logger.warning("WEBHOOK_URL is not set: no webhook, polling only")
            return
        receiver = self.receiver = WebhookReceiver(sync.wake)
        try:
            async with receiver.serving(self.settings.webhook_port):
                await register_webhook(api, receiver, url)
                await asyncio.Event().wait()
        except OSError as error:
            logger.warning("webhook route could not start (%s); polling only", error)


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
