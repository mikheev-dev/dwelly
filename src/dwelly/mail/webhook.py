"""Webhook side of the mailbox sync: signature check, the receiving route and registration.

The server posts a signed `message.received` event for every new inbound email. Polling stays the
source of truth (an event can be dropped, doubled or late), so the route only calls `wake()` to make
the next poll start at once. `WebhookReceiver` runs the HTTP route on the agent's own port;
`register_webhook` tells the server where to send events. The mock (`dwelly.mock.webhooks`) signs
with the same `sign`, so both sides agree by construction.
"""

import asyncio
import hmac
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from hashlib import sha256

import aiohttp
from aiohttp import web
from pydantic import ValidationError

from dwelly.core.log import log_context
from dwelly.mail.api import ApiError, MailboxApi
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
    """The agent's HTTP route for webhook deliveries; used by `Service`.

    Until `secret` is set (registration is in flight) a `ping` is accepted unchecked, because the
    server pings before it answers the registration that carries the secret; a `message.received`
    gets 503 so the server retries it. After that a bad signature is 401 and wakes nothing.
    """

    def __init__(self, wake: Callable[[], None]) -> None:
        self.wake = wake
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
        """`POST /webhooks/mail`: check the signature, answer at once, wake the poller."""
        body = await request.read()
        try:
            payload = WebhookPayload.model_validate(json.loads(body))
        except ValueError, ValidationError:
            logger.warning("webhook: body is not an event")
            return web.Response(status=400)
        secret = self.secret
        if secret is None:
            if payload.type == "ping":
                return web.Response(status=200)
            logger.warning("webhook: event before registration finished, asking retry")
            return web.Response(status=503)
        timestamp = request.headers.get(TIMESTAMP_HEADER, "")
        signature = request.headers.get(SIGNATURE_HEADER, "")
        if not verify(secret, timestamp, body, signature):
            logger.warning("webhook: bad signature on event %s", payload.id)
            return web.Response(status=401)
        if payload.type == "message.received":
            with log_context(message_id=payload.data.message_id or ""):
                logger.info("webhook: message.received %s, waking sync", payload.id)
            self.wake()
        return web.Response(status=200)


async def register_webhook(
    api: MailboxApi, receiver: WebhookReceiver, url: str
) -> bool:
    """Make the server send events to `url`; True when it is known to work.

    Reuses the current subscription when it already has this URL (its secret is returned by the
    server, so a restart does not rotate it); otherwise registers and logs the ping. Never raises:
    any failure is a warning and the agent goes on polling.
    """
    try:
        current = await api.current_subscription()
        if current is not None and current.url == url:
            receiver.secret = current.secret
            logger.info("webhook: reusing the subscription for %s", url)
            return True
        receiver.secret = (
            None  # the ping that comes with the registration is signed anew
        )
        result = await api.subscribe(url)
    except ApiError as error:
        logger.warning("webhook: registration failed (%s); polling only", error)
        return False
    receiver.secret = result.subscription.secret
    ping = result.ping
    if ping.delivered:
        logger.info("webhook: ping delivered (http %s) to %s", ping.http_status, url)
        return True
    logger.warning(
        "webhook: ping not delivered (http %s, error %s) to %s; polling covers the gap",
        ping.http_status,
        ping.error,
        url,
    )
    return False


async def discover_tunnel_url(
    metrics_url: str, attempts: int = 20, delay_s: float = 2.0
) -> str | None:
    """The webhook URL of a cloudflared quick tunnel, read from its metrics `/quicktunnel`.

    cloudflared needs a few seconds after start before it has a hostname, hence the retries.
    Returns None when it never shows one; `WEBHOOK_URL` in `.env` always wins over this helper.
    """
    endpoint = metrics_url.rstrip("/") + "/quicktunnel"
    async with aiohttp.ClientSession() as session:
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(delay_s)
            try:
                async with session.get(
                    endpoint, timeout=aiohttp.ClientTimeout(total=5)
                ) as response:
                    data = await response.json(content_type=None)
            except aiohttp.ClientError, TimeoutError, ValueError:
                continue
            hostname = data.get("hostname") if isinstance(data, dict) else None
            if isinstance(hostname, str) and hostname:
                return f"https://{hostname}{WEBHOOK_PATH}"
    logger.warning("webhook: no tunnel hostname from %s", endpoint)
    return None
