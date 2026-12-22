"""The e2e harness: the real mock mailbox and the real `dwelly` service in one event loop.

Only the model client and the correspondents are scripted. Tests assert on the mock's
mailbox and on what the agent stored, never on prompts.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from dwelly.core.config import MockSettings, Settings
from dwelly.mail.api import MailboxApi
from dwelly.mail.sync import SyncTiming
from dwelly.mail.wire import Message
from dwelly.mock import build_app
from dwelly.mock.server import CONTROL_PREFIX, error_response
from dwelly.model.fakes import FakeModelClient
from dwelly.service import Service
from dwelly.store.records import CaseView
from dwelly.store.store import Store
from dwelly.triage.worker import TriageTiming
from tests.support import DbSchema, RuleModel

logger = logging.getLogger(__name__)

MAIL_KEY = "mocked"
CONTROL_KEY = "mock-control"
FAST = SyncTiming(interval_s=0.03, backoff_base_s=0.03, backoff_cap_s=0.1)


class Harness:
    """One running system for a test: mock server, `Service`, `Store` and a client on the mock.

    Start with `async with Harness.running(db) as h`. Knobs: `inject` plays a correspondent,
    `fail_mail_api*` and `restart_mock` break the mailbox, `restart_service` restarts the agent.
    """

    def __init__(
        self,
        db: DbSchema,
        timing: SyncTiming = FAST,
        model: FakeModelClient | None = None,
    ) -> None:
        self.db = db
        self.timing = timing
        self.model = model or RuleModel()
        self.mock_settings = MockSettings(
            api_key=MAIL_KEY, control_key=CONTROL_KEY, ANTHROPIC_API_KEY="unused"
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
        timing: SyncTiming = FAST,
        model: FakeModelClient | None = None,
    ) -> AsyncIterator[Harness]:
        """Start mock and service; on exit stop them and close the store and sessions.

        `model` stands in for the language model; the default `RuleModel` files every
        email as one routine case.
        """
        harness = cls(db, timing, model)
        harness.store = await Store.open(db.url, schema=db.schema)
        harness.http = aiohttp.ClientSession()
        await harness.start_mock()
        harness.api = MailboxApi(harness.base_url, MAIL_KEY, harness.http)
        await harness.start_service()
        try:
            yield harness
        finally:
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
        settings = Settings(
            base_url=self.base_url, api_key=MAIL_KEY, database_url=self.db.url
        )
        self.service = Service(
            settings,
            schema=self.db.schema,
            timing=self.timing,
            model=self.model,  # type: ignore[arg-type]
            triage_timing=TriageTiming(interval_s=0.03),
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
