import asyncio
import hmac
import json
import logging
import re
import secrets
import time

from aiohttp import web

from .mailbox import Mailbox, Record
from .transport import callback

log = logging.getLogger(__name__)


def sign(secret: str, timestamp: str, body: bytes) -> str:
    return (
        "sha256="
        + hmac.digest(secret.encode(), timestamp.encode() + b"." + body, "sha256").hex()
    )


class Hooks:
    def __init__(self, url: str, box: Mailbox) -> None:
        if url != "http://agent:8091/webhooks/mail" and not re.fullmatch(
            r"http://127\.0\.0\.1:[0-9]{1,5}/webhooks/mail", url
        ):
            raise ValueError("Invalid local webhook")
        self.url = url
        self.box = box
        self.subscription: Record | None = None
        self.tasks: set[asyncio.Task[None]] = set()
        self.held: dict[str, Record] = {}

    async def close(self, app: web.Application) -> None:
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.held.clear()

    def event(self, data: Record) -> Record:
        return {
            "id": "evt_" + secrets.token_hex(8),
            "created_at": self.box.now.isoformat(),
            "type": "message.received" if data else "ping",
            "data": data,
        }

    async def register(self, request: web.Request) -> web.Response:
        data = await request.json()
        if not isinstance(data, dict) or data.get("url") != self.url:
            raise ValueError("callback")
        await self.close(request.app)
        sub = {
            "id": "sub_" + secrets.token_hex(8),
            "url": self.url,
            "secret": secrets.token_urlsafe(),
            "created_at": self.box.now.isoformat(),
        }
        self.subscription = sub
        status = await self.post(self.event({}), 1)
        ok = status is not None and 200 <= status < 300
        return web.json_response(
            {
                "subscription": sub,
                "ping": {
                    "delivered": ok,
                    "http_status": status,
                    "error": None if ok else "ping failed",
                },
            },
            status=201,
        )

    async def post(self, event: Record, attempt: int) -> int | None:
        assert self.subscription
        ts = str(int(time.time()))
        body = json.dumps(event, separators=(",", ":")).encode()
        return await callback(
            self.url,
            body,
            {
                "Content-Type": "application/json",
                "X-Sim-Event-Id": event["id"],
                "X-Sim-Delivery-Attempt": str(attempt),
                "X-Sim-Timestamp": ts,
                "X-Sim-Signature": sign(self.subscription["secret"], ts, body),
            },
        )

    async def deliver(self, event: Record) -> None:
        for attempt, delay in enumerate((0, 2, 5, 15), 1):
            if delay:
                await asyncio.sleep(delay)
            status = await self.post(event, attempt)
            if status and 200 <= status < 300:
                return
            log.warning("Callback %s attempt %d failed", event["id"], attempt)

    def schedule(self, event: Record) -> None:
        task = asyncio.create_task(self.deliver(event))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def notify(self, msg: Record, mode: str) -> None:
        if not self.subscription or mode == "omit":
            return
        event = self.event({"message_id": msg["id"], "thread_id": msg["thread_id"]})
        if mode == "hold":
            self.held[msg["id"]] = event
        else:
            self.schedule(event)
            if mode == "duplicate":
                self.schedule(event)
