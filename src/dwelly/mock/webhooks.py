"""The mock's webhooks: one subscription per mailbox, signed deliveries, retries and faults.

`MockWebhooks` is fed by `MockMailbox` (every inbound email) and by `MockServer`'s
`/subscriptions` routes. It behaves as the spec's Webhooks section says: a new secret on every
registration, an immediate `ping` whose result is returned, HMAC headers, retries after 2, 5 and
15 real seconds, no event for mail the agency sends. `WebhookFaults` adds the misbehaviour the spec
warns about (duplicates, drops, reordering) for tests.
"""

import asyncio
import json
import logging
import random
import secrets
import string
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import aiohttp

from dwelly.mail.webhook import (
    ATTEMPT_HEADER,
    EVENT_ID_HEADER,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    sign,
)
from dwelly.mail.wire import (
    PingResult,
    Subscribed,
    Subscription,
    WebhookData,
    WebhookPayload,
    format_time,
)

logger = logging.getLogger(__name__)

TOKEN_ALPHABET = string.ascii_letters + string.digits
RETRY_DELAYS_S = (2.0, 5.0, 15.0)
DELIVERY_TIMEOUT_S = 5.0
Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class WebhookFaults:
    """Rates (0..1) of the spec's "not guaranteed" cases; `reorder` delays an event by up to `delay_s`."""

    duplicate: float = 0.0
    drop: float = 0.0
    reorder: float = 0.0
    delay_s: float = 0.4

    @classmethod
    def parse(cls, text: str) -> WebhookFaults:
        """From `duplicate=0.3,drop=0.2,reorder=0.3`; empty text means no faults. `ValueError` if wrong."""
        rates: dict[str, float] = {}
        for part in filter(None, (p.strip() for p in text.split(","))):
            name, _, value = part.partition("=")
            if name not in ("duplicate", "drop", "reorder"):
                raise ValueError(f"unknown webhook fault: {name!r}")
            rates[name] = float(value)
            if not 0 <= rates[name] <= 1:
                raise ValueError(f"webhook fault rate must be 0..1: {part!r}")
        return cls(**rates)


def new_id(prefix: str) -> str:
    return prefix + "".join(secrets.choice(TOKEN_ALPHABET) for _ in range(12))


class MockWebhooks:
    """One mailbox's webhook subscription and the deliveries to it.

    `notify_received` is sync (the mailbox calls it from its sync core) and only schedules a task;
    `subscribe` awaits the ping so its result goes into the response. `sleep` and `rng` are
    injectable for tests; `settle()` waits for scheduled deliveries (tests), `close()` cancels them.
    """

    def __init__(
        self,
        now: Callable[[], datetime],
        session: aiohttp.ClientSession | None = None,
        faults: WebhookFaults | None = None,
        retry_delays_s: tuple[float, ...] = RETRY_DELAYS_S,
        sleep: Sleep = asyncio.sleep,
        rng: random.Random | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.now = now
        self.session = session
        self.faults = faults or WebhookFaults()
        self.retry_delays_s = retry_delays_s
        self.sleep = sleep
        self.rng = rng or random.Random()
        self.clock = clock or time.time
        self.subscription: Subscription | None = None
        self.tasks: set[asyncio.Task[None]] = set()

    async def subscribe(self, url: str) -> Subscribed:
        """Replace the subscription (new secret) and ping the URL once, without retries."""
        self.subscription = Subscription(
            id=new_id("sub_"),
            url=url,
            secret=new_id("whsec_"),
            created_at=format_time(self.now()),
        )
        payload = self.event("ping", WebhookData())
        status, error = await self.post(self.subscription, payload, attempt=1)
        delivered = status is not None and 200 <= status < 300
        return Subscribed(
            subscription=self.subscription,
            ping=PingResult(
                delivered=delivered,
                http_status=status,
                error=None if delivered else (error or f"HTTP {status}"),
            ),
        )

    def notify_received(self, message_id: str, thread_id: str) -> None:
        """Schedule a `message.received` for an inbound email (the mailbox calls this)."""
        subscription = self.subscription
        if subscription is None:
            return
        payload = self.event(
            "message.received", WebhookData(message_id=message_id, thread_id=thread_id)
        )
        faults = self.faults
        if self.rng.random() < faults.drop:
            logger.info("mock webhook: dropping %s", payload.id)
            return
        copies = 2 if self.rng.random() < faults.duplicate else 1
        for _ in range(copies):
            delay = (
                self.rng.uniform(0, faults.delay_s)
                if self.rng.random() < faults.reorder
                else 0.0
            )
            task = asyncio.create_task(self.deliver(subscription, payload, delay))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def deliver(
        self, subscription: Subscription, payload: WebhookPayload, delay_s: float
    ) -> None:
        """Send with retries after 2, 5 and 15 s on a non-2xx answer or a timeout."""
        if delay_s:
            await self.sleep(delay_s)
        delays = (0.0, *self.retry_delays_s)
        for attempt, delay in enumerate(delays, start=1):
            if delay:
                await self.sleep(delay)
            status, _ = await self.post(subscription, payload, attempt)
            if status is not None and 200 <= status < 300:
                return
        logger.warning("mock webhook: gave up on %s", payload.id)

    async def post(
        self, subscription: Subscription, payload: WebhookPayload, attempt: int
    ) -> tuple[int | None, str | None]:
        """One signed POST; returns (HTTP status or None, error text or None). Never raises."""
        body = json.dumps(payload.model_dump(mode="json", exclude_none=True)).encode()
        timestamp = str(int(self.clock()))
        headers = {
            "Content-Type": "application/json",
            TIMESTAMP_HEADER: timestamp,
            SIGNATURE_HEADER: sign(subscription.secret, timestamp, body),
            EVENT_ID_HEADER: payload.id,
            ATTEMPT_HEADER: str(attempt),
        }
        session = self.session
        if session is None:
            return None, "no HTTP session"
        try:
            async with session.post(
                subscription.url,
                data=body,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=DELIVERY_TIMEOUT_S),
            ) as response:
                return response.status, None
        except (aiohttp.ClientError, TimeoutError) as error:
            return None, f"{type(error).__name__}: {error}"

    def event(
        self, kind: Literal["message.received", "ping"], data: WebhookData
    ) -> WebhookPayload:
        return WebhookPayload(
            id=new_id("evt_"),
            type=kind,
            created_at=format_time(self.now()),
            data=data,
        )

    async def settle(self) -> None:
        """Wait until every scheduled delivery has finished (tests)."""
        while self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)

    async def close(self) -> None:
        """Cancel deliveries still waiting (shutdown)."""
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
