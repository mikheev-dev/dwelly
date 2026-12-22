"""The e2e harness: the real mock mailbox and the real `dwelly` service in one event loop.

Only the model client and the correspondents are scripted. Tests assert on the mock's
mailbox and on what the agent stored, never on prompts.
"""

import asyncio
import logging
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from dwelly.agent.dispatcher import DispatcherTiming
from dwelly.agent.loop import AgentTiming
from dwelly.core.config import MockSettings, Settings
from dwelly.mail.api import MailboxApi
from dwelly.mail.poller import PollTiming
from dwelly.mail.webhook import sign
from dwelly.mail.wire import Message
from dwelly.mock import build_app
from dwelly.mock.server import CONTROL_PREFIX, WEBHOOKS, error_response
from dwelly.model.fakes import FakeModelClient
from dwelly.service import Service
from dwelly.store.records import CaseView
from dwelly.store.store import Store
from dwelly.triage.worker import TriageTiming
from tests.support import DbSchema, RuleModel

logger = logging.getLogger(__name__)

PLAYER_TICK_S = 0.05
MAIL_KEY = "mocked"
CONTROL_KEY = "mock-control"
FAST = PollTiming(interval_s=0.03, backoff_base_s=0.03, backoff_cap_s=0.1)


def free_port() -> int:
    """A TCP port nobody listens on right now (for the agent's webhook route)."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


@dataclass(frozen=True)
class WebhookSetup:
    """Webhook knobs of a harness: the agent registers `url` (None: no webhook) and serves `port`;
    `faults` is the mock's `MOCK_WEBHOOK_FAULTS` text."""

    port: int
    url: str | None
    faults: str = ""

    @classmethod
    def working(cls, faults: str = "") -> WebhookSetup:
        """The agent's route is reachable at the URL it registers."""
        port = free_port()
        return cls(port, f"http://127.0.0.1:{port}/webhooks/mail", faults)

    @classmethod
    def dead(cls) -> WebhookSetup:
        """The URL registered points at a port nobody serves."""
        return cls(free_port(), f"http://127.0.0.1:{free_port()}/webhooks/mail")


@dataclass
class Correspondent:
    """A scripted person: `replies` are said in order, one per email the agency sends them."""

    email: str
    replies: list[str] = field(default_factory=list)


class Harness:
    """One running system for a test: mock server, `Service`, `Store` and a client on the mock.

    Start with `async with Harness.running(db) as h`. Knobs: `inject` plays a correspondent,
    `play` answers the agency's mail with scripted replies, `fail_mail_api*` and `restart_mock`
    break the mailbox, `restart_service` restarts the agent. Pass `case_model` to run the
    dispatcher and the case agent too (without it only sync and triage run).
    """

    def __init__(
        self,
        db: DbSchema,
        timing: PollTiming = FAST,
        model: FakeModelClient | None = None,
        case_model: FakeModelClient | None = None,
        webhook: WebhookSetup | None = None,
    ) -> None:
        self.db = db
        self.webhook = webhook
        self.timing = timing
        self.model = model or RuleModel()
        self.case_model = case_model
        self.players: asyncio.Task[None] | None = None
        self.mock_settings = MockSettings(
            api_key=MAIL_KEY,
            control_key=CONTROL_KEY,
            ANTHROPIC_API_KEY="unused",
            webhook_faults=webhook.faults if webhook else "",
        )
        self.mock: TestServer | None = None
        self.port: int | None = None
        self.mail_requests = 0
        self.fault: tuple[int, str] | None = None
        self.bad_body: dict[str, Any] | None = None
        self.service: Service | None = None
        self.service_task: asyncio.Task[None] | None = None
        self.store: Store
        self.api: MailboxApi
        self.http: aiohttp.ClientSession

    @classmethod
    @asynccontextmanager
    async def running(
        cls,
        db: DbSchema,
        timing: PollTiming = FAST,
        model: FakeModelClient | None = None,
        case_model: FakeModelClient | None = None,
        webhook: WebhookSetup | None = None,
    ) -> AsyncIterator[Harness]:
        """Start mock and service; on exit stop them and close the store and sessions.

        `webhook` turns webhooks on (see `WebhookSetup`). `model` stands in for triage's model; the default `RuleModel` files every email as
        one routine case. `case_model` stands in for the case agent's model.
        """
        harness = cls(db, timing, model, case_model, webhook)
        harness.store = await Store.open(db.url, schema=db.schema)
        harness.http = aiohttp.ClientSession()
        await harness.start_mock()
        harness.api = MailboxApi(harness.base_url, MAIL_KEY, harness.http)
        await harness.start_service()
        try:
            yield harness
        finally:
            await harness.stop_players()
            await harness.stop_service()
            await harness.stop_mock()
            await harness.http.close()
            await harness.store.close()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    # --- the mock -------------------------------------------------------------------------

    @web.middleware
    async def faults(
        self,
        request: web.Request,
        handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    ) -> web.StreamResponse:
        """Count mail API requests; answer them with the scripted error while one is set."""
        if request.path.startswith(CONTROL_PREFIX):
            return await handler(request)
        self.mail_requests += 1
        if self.bad_body is not None:
            return web.json_response(self.bad_body)
        if self.fault is not None:
            status, code = self.fault
            return error_response(status, code, "scripted failure")
        return await handler(request)

    async def start_mock(self) -> None:
        """Start the real mock app on a local port, with the fault middleware in front."""
        app = await build_app(self.mock_settings)
        app.middlewares.insert(0, self.faults)
        self.mock = TestServer(app, port=self.port)  # same port after a restart
        await self.mock.start_server()
        self.port = self.mock.port

    async def stop_mock(self) -> None:
        if self.mock is not None:
            await self.mock.close()
            self.mock = None

    async def restart_mock(self) -> None:
        """A new mock process: empty mailbox, new run token, same address."""
        await self.stop_mock()
        await self.start_mock()

    def fail_mail_api(self, status: int, code: str) -> None:
        """Answer every mail API request with this error until `heal_mail_api`."""
        self.fault = (status, code)

    def fail_mail_api_with_body(self, body: dict[str, Any]) -> None:
        """Answer mail API requests with 200 and a body that is not the spec's shape."""
        self.bad_body = body

    def heal_mail_api(self) -> None:
        """Remove scripted failures."""
        self.fault = None
        self.bad_body = None

    # --- the service ----------------------------------------------------------------------

    async def start_service(self) -> None:
        """Run `Service.run()` as a background task."""
        hook = self.webhook
        settings = Settings(
            base_url=self.base_url,
            api_key=MAIL_KEY,
            database_url=self.db.url,
            webhook_url=hook.url if hook else None,
            webhook_port=hook.port if hook else 8091,
        )
        self.service = Service(
            settings,
            schema=self.db.schema,
            timing=self.timing,
            model=self.model,  # type: ignore[arg-type]
            triage_timing=TriageTiming(interval_s=0.03),
            case_model=self.case_model,  # type: ignore[arg-type]
            dispatcher_timing=DispatcherTiming(interval_s=0.03),
            agent_timing=AgentTiming(pending_wait_s=1.0, pending_poll_s=0.02),
        )
        self.service_task = asyncio.create_task(self.service.run())

    async def stop_service(self) -> None:
        """Cancel the service task and wait for it to close its store."""
        task, self.service_task = self.service_task, None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def post_webhook(
        self, body: bytes, secret: str, timestamp: str = "1767225600"
    ) -> int:
        """Post `body` to the agent's webhook route, signed with `secret`; returns the HTTP status."""
        assert self.webhook is not None
        async with self.http.post(
            f"http://127.0.0.1:{self.webhook.port}/webhooks/mail",
            data=body,
            headers={
                "X-Sim-Timestamp": timestamp,
                "X-Sim-Signature": sign(secret, timestamp, body),
            },
        ) as response:
            return response.status

    def subscription_secret(self) -> str | None:
        """The secret the mock issued to the agent (None before registration)."""
        assert self.mock is not None
        subscription = self.mock.app[WEBHOOKS].subscription
        return subscription.secret if subscription else None

    def service_receiver_secret(self) -> str | None:
        """The secret the agent verifies deliveries with (None before registration)."""
        receiver = self.service.receiver if self.service else None
        return receiver.secret if receiver else None

    async def restart_service(self) -> None:
        """Stop and start the agent; the database keeps its state, like a real restart."""
        await self.stop_service()
        await self.start_service()

    # --- correspondents and observations --------------------------------------------------

    async def inject(
        self,
        text: str,
        sender: str = "aisha.rahman@example.com",
        subject: str | None = "Help",
        in_reply_to: str | None = None,
    ) -> Message:
        """Put an inbound email into the mock mailbox (`/_mock/inbound`)."""
        body: dict[str, Any] = {
            "from": {"email": sender},
            "subject": subject,
            "text": text,
            "in_reply_to": in_reply_to,
        }
        async with self.http.post(
            f"{self.base_url}/_mock/inbound",
            json={k: v for k, v in body.items() if v is not None},
            headers={"Authorization": f"Bearer {CONTROL_KEY}"},
        ) as response:
            response.raise_for_status()
            return Message.model_validate(await response.json())

    def play(self, *people: Correspondent) -> None:
        """Answer the agency's emails to these people with their scripted replies.

        A reply is injected (in reply to the agency's email) once the agency is idle: no case
        is being worked on. So a run is never interrupted by the very person it just wrote to;
        tests that want an interruption use `inject` themselves.
        """
        self.players = asyncio.create_task(
            self.answer_loop({p.email: p for p in people})
        )

    async def stop_players(self) -> None:
        task, self.players = self.players, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def idle(self) -> bool:
        """True when no case is claimed and nothing waits for triage."""
        busy = await self.store.pool.fetchval(
            "SELECT count(*) FROM cases WHERE claimed_by IS NOT NULL"
        )
        return not busy and not await self.store.untriaged_inbound(1)

    async def answer_loop(self, people: dict[str, Correspondent]) -> None:
        answered: set[str] = set()
        while True:
            await asyncio.sleep(PLAYER_TICK_S)
            for mail in await self.outbox():
                person = people.get(mail.to[0].email)
                if mail.id in answered or person is None or not person.replies:
                    continue
                if not await self.idle():
                    break
                answered.add(mail.id)
                await self.inject(
                    person.replies.pop(0),
                    person.email,
                    subject=f"Re: {mail.subject}",
                    in_reply_to=mail.id,
                )

    async def outbox(self) -> list[Message]:
        """Emails the agency sent, as the mock saw them."""
        page = await self.api.list_page(direction="outbound")
        return page.messages

    async def case(
        self, party: str | None = None, title: str | None = None
    ) -> CaseView | None:
        """The one case whose party or title matches (None when there is none yet)."""
        found = [
            case
            for case in await self.store.open_cases_for_triage()
            if (party is None or any(p.email == party for p in case.parties))
            and (title is None or title.lower() in case.title.lower())
        ]
        assert len(found) <= 1, f"several cases match: {[c.title for c in found]}"
        return found[0] if found else None

    async def wait_for_case(
        self,
        party: str | None = None,
        title: str | None = None,
        timeout_s: float = 10.0,
    ) -> CaseView:
        """Wait until `case(party, title)` exists, then return it."""

        async def exists() -> bool:
            return await self.case(party, title) is not None

        await self.wait_until(exists, timeout_s)
        case = await self.case(party, title)
        assert case is not None
        return case

    async def wait_triaged(self, count: int, timeout_s: float = 10.0) -> None:
        """Wait until `count` emails are stored and none is left untriaged."""

        async def done() -> bool:
            return len(
                await self.store.message_ids()
            ) >= count and not await self.store.untriaged_inbound(count)

        await self.wait_until(done, timeout_s)

    async def wait_until(
        self, condition: Callable[[], Awaitable[bool]], timeout_s: float = 10.0
    ) -> None:
        """Poll `condition` until it is true; fail with the elapsed time otherwise.

        The timeout is real seconds (the mock clock runs x20; no test needs sim time yet).
        """
        deadline = asyncio.get_running_loop().time() + timeout_s
        while not await condition():
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError(f"condition not met within {timeout_s}s")
            await asyncio.sleep(0.02)

    async def wait_for_messages(self, count: int, timeout_s: float = 10.0) -> None:
        """Wait until the store holds at least `count` messages."""

        async def stored() -> bool:
            return len(await self.store.message_ids()) >= count

        await self.wait_until(stored, timeout_s)
