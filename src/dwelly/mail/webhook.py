"""Webhooks: signature check, the receiving route and the registration with the server.

The server posts a signed `message.received` event for every new inbound email. Polling
(`dwelly.mail.poller`) stays the source of truth (an event can be dropped, doubled or late), so the
route only calls `poll_now()` to make the next poll start at once. `WebhookReceiver` runs the HTTP
route on the agent's own port and registers its URL with the server. The mock
(`dwelly.mock.webhooks`) signs with the same `sign`, so both sides agree by construction.
"""

import asyncio
import hmac
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from hashlib import sha256

from aiohttp import web
from pydantic import ValidationError

from dwelly.core.log import log_context
from dwelly.mail.api import ApiError, MailboxApi
from dwelly.mail.poller import PollTiming, backoff_delay
from dwelly.mail.wire import WebhookPayload

logger = logging.getLogger(__name__)

WEBHOOK_PATH = "/webhooks/mail"
TIMESTAMP_HEADER = "X-Sim-Timestamp"
SIGNATURE_HEADER = "X-Sim-Signature"
EVENT_ID_HEADER = "X-Sim-Event-Id"
ATTEMPT_HEADER = "X-Sim-Delivery-Attempt"


def sign(secret: str, timestamp: str, body: bytes) -> str:
    """`sha256=<hex>` of HMAC-SHA256(secret, timestamp + "." + raw body), as the spec defines."""
    message = timestamp.encode() + b"." + body
    digest = hmac.new(secret.encode(), message, sha256).hexdigest()
    return f"sha256={digest}"


def verify(secret: str, timestamp: str, body: bytes, signature: str) -> bool:
    """True when `signature` matches the body; constant-time compare."""
    return hmac.compare_digest(
        sign(secret, timestamp, body).encode(), signature.encode("utf-8", "replace")
    )


class WebhookReceiver:
    """The agent's HTTP route for webhook deliveries and its registration; used by `Service`.

    Until `secret` is set (registration is in flight, or failed) a `ping` is accepted unchecked,
    because the server pings before it answers the registration that carries the secret; a
    `message.received` gets 503 so the server retries it. After that a bad signature is 401 and
    wakes nothing. Only `register` writes `secret`. A 401 for an event still in flight after the
    secret rotated is harmless: polling picks that mail up anyway.
    """

    def __init__(self, poll_now: Callable[[], None]) -> None:
        self.poll_now = poll_now
        self.secret: str | None = None

    def build(self) -> web.Application:
        app = web.Application()
        app.add_routes([web.post(WEBHOOK_PATH, self.handle)])
        return app

    @asynccontextmanager
    async def serving(self, port: int, host: str = "0.0.0.0") -> AsyncIterator[int]:
        """Serve the route while the block runs; yields the bound port (useful with port 0)."""
        runner = web.AppRunner(self.build(), access_log=None)
        await runner.setup()
        try:
            site = web.TCPSite(runner, host, port)
            await site.start()
            bound: int = runner.addresses[0][1]
            logger.info("webhook route listening on port %d", bound)
            yield bound
        finally:
            await runner.cleanup()

    async def handle(self, request: web.Request) -> web.Response:
        """`POST /webhooks/mail`: check the signature, answer at once, ask the poller to poll.

        Never raises: every outcome is a status code. The signature is checked on the raw body
        before it is parsed, so an unsigned body never reaches the parser.
        """
        body = await request.read()
        secret = self.secret
        if secret is not None:
            timestamp = request.headers.get(TIMESTAMP_HEADER, "")
            signature = request.headers.get(SIGNATURE_HEADER, "")
            if not verify(secret, timestamp, body, signature):
                logger.warning("webhook: bad signature")
                return web.Response(status=401)
        try:
            payload = WebhookPayload.model_validate(json.loads(body))
        except ValueError, ValidationError:
            logger.warning("webhook: body is not an event")
            return web.Response(status=400)
        if secret is None:
            if payload.type == "ping":
                return web.Response(status=200)
            logger.warning("webhook: event before registration finished, asking retry")
            return web.Response(status=503)
        if payload.type == "message.received":
            with log_context(message_id=payload.data.message_id or ""):
                logger.debug("webhook: message.received %s, polling now", payload.id)
            self.poll_now()
        elif payload.type != "ping":
            logger.debug(
                "webhook: ignoring event %s of type %s", payload.id, payload.type
            )
        return web.Response(status=200)

    async def run(
        self, api: MailboxApi, url: str, port: int, timing: PollTiming | None = None
    ) -> None:
        """Serve the route, register `url` (retrying), and stay up until cancelled.

        The route comes up first so the server's ping can reach it. While registration has not
        succeeded the route keeps its unregistered behaviour and polling covers the mail. Raises
        `OSError` when the port cannot be bound.
        """
        async with self.serving(port):
            await self.register_with_retry(api, url, timing or PollTiming())
            await asyncio.Event().wait()

    async def register_with_retry(
        self, api: MailboxApi, url: str, timing: PollTiming
    ) -> None:
        """Try `subscribe` until the server answers; back off on `ApiError`, give up on 401/403."""
        failures = 0
        while True:
            try:
                await self.subscribe(api, url)
                return
            except ApiError as error:
                if error.status in (401, 403):
                    logger.error(
                        "webhook: the API key was rejected (%s); polling only", error
                    )
                    return
                failures += 1
                delay = backoff_delay(failures, timing)
                logger.warning(
                    "webhook: registration failed (%s), retry in %.1fs", error, delay
                )
                await asyncio.sleep(delay)

    async def register(self, api: MailboxApi, url: str) -> bool:
        """One registration attempt; True when it is known to work. Never raises.

        Any `ApiError` is a warning (the agent goes on polling) and gives False.
        """
        try:
            return await self.subscribe(api, url)
        except ApiError as error:
            logger.warning("webhook: registration failed (%s); polling only", error)
            return False

    async def subscribe(self, api: MailboxApi, url: str) -> bool:
        """Make the server send events to `url`; True when the ping was delivered.

        Reuses the current subscription when it already has this URL (its secret is returned by the
        server, so a restart does not rotate it); otherwise registers and logs the ping. A ping that
        was not delivered is not an error (False, no retry: the server retries events itself).
        Raises `ApiError` when the server cannot be asked.
        """
        current = await api.current_subscription()
        if current is not None and current.url == url:
            self.secret = current.secret
            logger.info("webhook: reusing the subscription for %s", url)
            return True
        # The ping that comes with the registration is signed with the new secret.
        self.secret = None
        result = await api.subscribe(url)
        self.secret = result.subscription.secret
        ping = result.ping
        if ping.delivered:
            logger.info(
                "webhook: ping delivered (http %s) to %s", ping.http_status, url
            )
            return True
        logger.warning(
            "webhook: ping not delivered (http %s, error %s) to %s; polling covers the gap",
            ping.http_status,
            ping.error,
            url,
        )
        return False
