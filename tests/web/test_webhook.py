import asyncio

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from dwelly.mock.webhooks import sign
from dwelly.web.webhook import Listener


def test_events() -> None:
    async def run() -> None:
        listener = Listener()
        listener.secret = "secret"
        app = web.Application()
        app.router.add_post("/webhooks/mail", listener.accept)
        async with TestClient(TestServer(app)) as c:
            body = b'{"type":"message.received","data":{"message_id":"m"}}'
            headers = {
                "X-Sim-Timestamp": "100",
                "X-Sim-Signature": sign("secret", "100", body),
            }
            for data, status in [(body + b" ", 403), (body, 204)]:
                assert (
                    await c.post("/webhooks/mail", data=data, headers=headers)
                ).status == status
                assert listener.wake.is_set() == (status == 204)

    asyncio.run(run())
