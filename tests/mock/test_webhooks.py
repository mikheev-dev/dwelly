import asyncio
import json

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from dwelly.mock.server import application
from dwelly.mock.webhooks import sign
from tests.mock.test_mailbox import AUTH, CTRL, MAIL


def test_sign() -> None:
    assert (
        sign(
            "whsec_test",
            "1767225600",
            b'{"id":"evt_1","type":"ping","created_at":"2026-03-02T09:00:00.000Z","data":{}}',
        )
        == "sha256=8ada7f6581a9190c96e0e106fb7d70233bc4d0ff899052477d0ab832b32c6859"
    )


def test_hooks() -> None:
    async def run() -> None:
        events = asyncio.Queue()

        async def receive(r: web.Request) -> web.Response:
            await events.put((await r.read(), r.headers))
            return web.Response(status=204)

        app = web.Application()
        app.router.add_post("/webhooks/mail", receive)
        async with TestServer(app) as server:
            url = str(server.make_url("/webhooks/mail"))
            async with TestClient(TestServer(application("mail", "control", url))) as c:
                sub = await (
                    await c.post("/subscriptions", json={"url": url}, headers=AUTH)
                ).json()
                assert sub["ping"]["delivered"]
                await events.get()
                for mode in ("hold", "omit", "duplicate"):
                    await c.post(
                        "/_mock/inbound", json=dict(MAIL, delivery=mode), headers=CTRL
                    )
                first, headers = await asyncio.wait_for(events.get(), 1)
                assert (
                    sign(
                        sub["subscription"]["secret"], headers["X-Sim-Timestamp"], first
                    )
                    == headers["X-Sim-Signature"]
                )
                assert first == (await asyncio.wait_for(events.get(), 1))[0]
                assert json.loads(first)["data"]["message_id"] == "msg_3"
                await c.post(
                    "/_mock/release", json={"message_id": "msg_1"}, headers=CTRL
                )
                assert (
                    json.loads((await asyncio.wait_for(events.get(), 1))[0])["data"][
                        "message_id"
                    ]
                    == "msg_1"
                )

    asyncio.run(run())
