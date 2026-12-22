"""HTTP face of the mock mailbox: the spec's routes plus `/_mock/*` control routes.

Translates requests to `MockMailbox` calls and `MailboxError`s to the spec's error bodies.
The mailbox routes use the agent's API key, the `/_mock/*` routes a separate control key.
"""

import asyncio
import hmac
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import aiohttp
from aiohttp import web
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from dwelly.core.config import ConfigError, MockSettings
from dwelly.core.log import log_context
from dwelly.mail.wire import (
    Address,
    ContactList,
    CurrentSubscription,
    Direction,
    ErrorDetail,
    ErrorResponse,
    Role,
    SendMessage,
    Subscribe,
    WireModel,
    format_time,
    parse_time,
)
from dwelly.mock.mailbox import MailboxError, MockMailbox, Scenario, SimClock
from dwelly.mock.model_proxy import ModelProxy
from dwelly.mock.personas import HaikuWriter, Rehearsal, Writer
from dwelly.mock.transcript import build_transcript, render_text
from dwelly.mock.webhooks import MockWebhooks, WebhookFaults

logger = logging.getLogger(__name__)

CONTROL_PREFIX = "/_mock/"
DEFAULT_LIMIT = 50

MESSAGE_ID = web.RequestKey("message_id", str)
WEBHOOKS = web.AppKey("webhooks", MockWebhooks)
Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


class InboundBody(WireModel):
    """Body of `POST /_mock/inbound`: a person's email to the agency."""

    from_: Address = Field(alias="from")
    subject: str | None = None
    text: str
    in_reply_to: str | None = None
    to: list[Address] | None = None


class AdvanceBody(WireModel):
    """Body of `POST /_mock/advance`: jump the simulated clock forward."""

    minutes: float = Field(gt=0)


def error_response(status: int, code: str, message: str) -> web.Response:
    """The spec's error body (`{"error": {"code", "message"}}`) with `status`."""
    body = ErrorResponse(error=ErrorDetail(code=code, message=message))
    return web.json_response(body.model_dump(mode="json"), status=status)


def model_response(model: BaseModel, status: int = 200) -> web.Response:
    return web.json_response(
        model.model_dump(by_alias=True, mode="json"), status=status
    )


def invalid(message: str) -> MailboxError:
    """A 422 `validation_failed` error (raise it)."""
    return MailboxError(422, "validation_failed", message)


def describe_validation(error: ValidationError) -> str:
    """Name the offending fields; never echo the values sent."""
    fields = sorted(
        {".".join(str(part) for part in e["loc"]) or "body" for e in error.errors()}
    )
    return f"Invalid fields: {', '.join(fields)}."


async def read_body[T: BaseModel](request: web.Request, model: type[T]) -> T:
    """Parse the JSON body as `model`; bad JSON or fields raise a 422 `MailboxError`."""
    try:
        payload = await request.json()
    except json.JSONDecodeError, UnicodeDecodeError:
        raise invalid("Body must be valid JSON.") from None
    try:
        return model.model_validate(payload)
    except ValidationError as error:
        raise invalid(describe_validation(error)) from None


def query_choice[T](request: web.Request, name: str, kind: Any) -> T | None:
    """A query parameter validated as `kind` (a type or `Literal`); None when absent, 422 when invalid."""
    value = request.query.get(name)
    if value is None:
        return None
    try:
        return TypeAdapter(kind).validate_python(value)
    except ValidationError:
        raise invalid(f"Invalid query parameter: {name}.") from None


class MockServer:
    """Request handlers and middleware over one `MockMailbox` and its `SimClock`.

    Also owns the `ModelProxy`, whose routes are added to the same app, and, when a `scenario` is
    given and `scenario_mode` is not `off`, the `Rehearsal` that plays personas and beats.
    """

    def __init__(
        self,
        settings: MockSettings,
        mailbox: MockMailbox,
        clock: SimClock,
        session: aiohttp.ClientSession | None = None,
        scenario: Scenario | None = None,
        writer: Writer | None = None,
    ) -> None:
        self.settings = settings
        self.proxy = ModelProxy(settings, session)
        self.mailbox = mailbox
        self.clock = clock
        self.rehearsal: Rehearsal | None = None
        if scenario is not None and settings.scenario_mode != "off":
            self.rehearsal = Rehearsal(
                scenario,
                settings.scenario_mode,
                mailbox,
                clock,
                writer or HaikuWriter(self.proxy),
                max_usd=settings.max_usd,
                spent_usd=lambda: self.proxy.total_usd,
            )
        try:
            faults = WebhookFaults.parse(settings.webhook_faults)
        except ValueError as error:
            raise ConfigError(f"MOCK_WEBHOOK_FAULTS: {error}") from None
        self.webhooks = MockWebhooks(clock.now, faults=faults)
        mailbox.on_inbound = lambda m: self.webhooks.notify_received(m.id, m.thread_id)
        self.roles = {
            c.email.lower(): c.role for c in (scenario.contacts if scenario else [])
        }
        if scenario is not None:
            self.roles |= {p.email.lower(): p.role for p in scenario.personas}

    def build(self) -> web.Application:
        """The aiohttp app: middlewares, all routes and the proxy's session lifecycle."""
        app = web.Application(middlewares=[self.log_requests, self.guard])
        app.add_routes(
            [
                web.get("/messages", self.list_messages),
                web.post("/messages", self.send_message),
                web.get("/messages/{id}", self.read_message),
                web.get("/contacts", self.find_contacts),
                web.post("/subscriptions", self.subscribe),
                web.get("/subscriptions", self.current_subscription),
                web.post("/_mock/inbound", self.inbound),
                web.post("/_mock/advance", self.advance),
                web.get("/_mock/clock", self.read_clock),
                web.get("/_mock/transcript", self.transcript),
                web.get("/_mock/usage", self.usage),
                *self.proxy.routes(),
            ]
        )
        app.cleanup_ctx.append(self.proxy.lifespan)
        app.cleanup_ctx.append(self.rehearsal_lifespan)
        app.cleanup_ctx.append(self.webhook_lifespan)
        app[WEBHOOKS] = self.webhooks
        return app

    async def webhook_lifespan(self, app: web.Application) -> AsyncIterator[None]:
        """Give the webhooks an HTTP session for deliveries; cancel pending ones on shutdown."""
        async with aiohttp.ClientSession() as session:
            self.webhooks.session = session
            yield
            await self.webhooks.close()

    async def rehearsal_lifespan(self, app: web.Application) -> AsyncIterator[None]:
        """Run the rehearsal in the background while the app lives."""
        task = asyncio.create_task(self.rehearsal.run()) if self.rehearsal else None
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    @web.middleware
    async def log_requests(
        self, request: web.Request, handler: Handler
    ) -> web.StreamResponse:
        """Log one line per request, with the message id when a handler set it."""
        started = time.perf_counter()
        status = 500
        try:
            response = await handler(request)
            status = response.status
            return response
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000
            ids = {"message_id": request[MESSAGE_ID]} if MESSAGE_ID in request else {}
            with log_context(**ids):
                # every poll passes here: routine requests only at DEBUG
                logger.log(
                    logging.DEBUG if status < 400 else logging.INFO,
                    "mock %s %s -> %d in %.0fms",
                    request.method,
                    request.path,
                    status,
                    elapsed_ms,
                )

    @web.middleware
    async def guard(self, request: web.Request, handler: Handler) -> web.StreamResponse:
        """Check the bearer key and turn every failure into the spec's error shape."""
        key = (
            self.settings.control_key
            if request.path.startswith(CONTROL_PREFIX)
            else self.settings.api_key
        )
        expected = key.get_secret_value()
        given = request.headers.get("Authorization", "")
        if not hmac.compare_digest(
            given.encode("utf-8", "surrogateescape"), f"Bearer {expected}".encode()
        ):
            return error_response(401, "unauthorized", "Missing or unknown API key.")
        try:
            return await handler(request)
        except MailboxError as error:
            return error_response(error.status, error.code, error.message)
        except web.HTTPNotFound:
            return error_response(404, "not_found", "No such route.")
        except web.HTTPMethodNotAllowed:
            return error_response(405, "method_not_allowed", "Method not allowed.")

    async def list_messages(self, request: web.Request) -> web.Response:
        """`GET /messages`."""
        since_text = request.query.get("since")
        try:
            since = parse_time(since_text) if since_text is not None else None
        except ValueError:
            raise invalid("Invalid query parameter: since.") from None
        limit = query_choice(request, "limit", int)
        page = await self.mailbox.page(
            request.query.get("cursor"),
            since,
            query_choice(request, "direction", Direction),
            DEFAULT_LIMIT if limit is None else limit,
        )
        return model_response(page)

    async def send_message(self, request: web.Request) -> web.Response:
        message = await self.mailbox.send(await read_body(request, SendMessage))
        request[MESSAGE_ID] = message.id
        return model_response(message, 201)

    async def read_message(self, request: web.Request) -> web.Response:
        request[MESSAGE_ID] = request.match_info["id"]
        return model_response(await self.mailbox.get(request.match_info["id"]))

    async def find_contacts(self, request: web.Request) -> web.Response:
        contacts = await self.mailbox.contacts(
            request.query.get("email"), query_choice(request, "role", Role)
        )
        return model_response(ContactList(contacts=contacts))

    async def subscribe(self, request: web.Request) -> web.Response:
        """`POST /subscriptions`: one URL per mailbox, new secret, ping result in the answer."""
        body = await read_body(request, Subscribe)
        if not body.url.startswith(("http://", "https://")):
            raise invalid("Invalid fields: url.")
        return model_response(await self.webhooks.subscribe(body.url), 201)

    async def current_subscription(self, request: web.Request) -> web.Response:
        """`GET /subscriptions`."""
        return model_response(
            CurrentSubscription(subscription=self.webhooks.subscription)
        )

    async def inbound(self, request: web.Request) -> web.Response:
        """`POST /_mock/inbound`: how a test or script plays a correspondent."""
        body = await read_body(request, InboundBody)
        message = await self.mailbox.receive(
            body.from_, body.subject, body.text, body.in_reply_to, body.to
        )
        request[MESSAGE_ID] = message.id
        return model_response(message, 201)

    async def advance(self, request: web.Request) -> web.Response:
        """`POST /_mock/advance`: move simulated time forward; answers with the new time."""
        self.clock.advance((await read_body(request, AdvanceBody)).minutes)
        return await self.read_clock(request)

    async def read_clock(self, request: web.Request) -> web.Response:
        return web.json_response({"now": format_time(self.clock.now())})

    async def transcript(self, request: web.Request) -> web.Response:
        """`GET /_mock/transcript`: all mail by person as JSON, or `?format=text` for reading."""
        rehearsal = self.rehearsal
        transcript = build_transcript(
            self.mailbox,
            self.clock.now(),
            self.settings.scenario_mode,
            sorted(rehearsal.selected) if rehearsal else [],
            self.roles,
            list(rehearsal.fired.values()) if rehearsal else [],
            rehearsal.manual_steps() if rehearsal else [],
        )
        if request.query.get("format") == "text":
            return web.Response(text=render_text(transcript))
        return model_response(transcript)

    async def usage(self, request: web.Request) -> web.Response:
        """`GET /_mock/usage`: the agent's model cost (through the proxy) and the personas' cost, apart."""
        personas = self.rehearsal.usage if self.rehearsal else None
        agent_usd = self.proxy.total_usd
        persona_usd = personas.usd if personas else 0.0
        return web.json_response(
            {
                "agent": {
                    "calls": self.proxy.calls,
                    "usd": agent_usd,
                    "usd_by_model": self.proxy.usd_by_model,
                },
                "personas": {
                    "calls": personas.calls if personas else 0,
                    "prompt_tokens": personas.prompt_tokens if personas else 0,
                    "completion_tokens": personas.completion_tokens if personas else 0,
                    "usd": persona_usd,
                },
                "total_usd": agent_usd + persona_usd,
                "max_usd": self.settings.max_usd,
            }
        )


def create_app(
    settings: MockSettings,
    mailbox: MockMailbox,
    clock: SimClock,
    session: aiohttp.ClientSession | None = None,
    scenario: Scenario | None = None,
    writer: Writer | None = None,
) -> web.Application:
    """`session` is the HTTP session for the upstream LLM; by default the app owns one.

    `scenario` switches on personas and beats (per `settings.scenario_mode`); `writer` replaces
    the Haiku writer (tests).
    """
    return MockServer(settings, mailbox, clock, session, scenario, writer).build()
