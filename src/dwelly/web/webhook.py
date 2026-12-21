import asyncio
import hmac
import json

from aiohttp import web

from dwelly.infrastructure.api import API


class Listener:
    def __init__(self) -> None:
        self.secret = ""
        self.registering = False
        self.wake = asyncio.Event()

    async def accept(self, request: web.Request) -> web.Response:
        raw = await request.read()
        try:
            event = json.loads(raw)
            kind = event["type"]
            if self.registering and kind == "ping":
                return web.Response(status=204)
            stamp = request.headers["X-Sim-Timestamp"]
            signature = (
                "sha256="
                + hmac.digest(
                    self.secret.encode(), stamp.encode() + b"." + raw, "sha256"
                ).hex()
            )
            if not self.secret or not hmac.compare_digest(
                signature, request.headers["X-Sim-Signature"]
            ):
                raise web.HTTPForbidden()
            if kind == "message.received" and event["data"]["message_id"]:
                self.wake.set()
            elif kind != "ping":
                raise web.HTTPBadRequest()
        except ValueError, TypeError, KeyError:
            raise web.HTTPBadRequest() from None
        return web.Response(status=204)

    async def subscribe(self, api: API, url: str) -> bool:
        sub = (await api.request("GET", "/subscriptions"))["subscription"]
        if sub and sub["url"] == url:
            self.secret = sub["secret"]
            return True
        self.registering = True
        try:
            try:
                result = await api.request("POST", "/subscriptions", json={"url": url})
            except RuntimeError:
                existing = (await api.request("GET", "/subscriptions"))["subscription"]
                if not existing or existing["url"] != url:
                    raise
                self.secret = existing["secret"]
                return False
            self.secret = result["subscription"]["secret"]
            return result["ping"]["delivered"]
        finally:
            self.registering = False
