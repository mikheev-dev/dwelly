import asyncio

from aiohttp.test_utils import TestClient, TestServer

from dwelly.mock.server import application

AUTH = {"Authorization": "Bearer mail"}
CTRL = {"Authorization": "Bearer control"}
MAIL = {
    "from": {"email": "aisha.rahman@example.com"},
    "subject": "Lock",
    "text": "broken",
}


def test_exchange() -> None:
    async def run() -> None:
        async with TestClient(TestServer(application("mail", "control"))) as c:
            assert (
                await c.post("/messages", headers={"Authorization": "Bearer inactive"})
            ).status == 403
            assert (await c.get("/messages", headers=CTRL)).status == 401
            assert (
                await c.post("/_mock/inbound", headers=AUTH, json=MAIL)
            ).status == 401
            assert (await c.get("/contacts", headers=AUTH)).status == 400
            assert (
                await (
                    await c.get("/contacts?email=nobody@example.com", headers=AUTH)
                ).json()
            ) == {"contacts": []}
            assert (
                len(
                    (
                        await (
                            await c.get("/contacts?role=landlord", headers=AUTH)
                        ).json()
                    )["contacts"]
                )
                == 2
            )
            a = await (await c.post("/_mock/inbound", headers=CTRL, json=MAIL)).json()
            assert a["id"] == "msg_1"
            for payload, code in [
                ({"to": ["bad"], "text": "a"}, 422),
                ({"to": ["a@example.com"], "text": "a", "in_reply_to": "missing"}, 404),
            ]:
                assert (
                    await c.post("/messages", headers=AUTH, json=payload)
                ).status == code
            b = await (
                await c.post(
                    "/messages",
                    headers=AUTH,
                    json={
                        "to": [MAIL["from"]["email"]],
                        "text": "access?",
                        "in_reply_to": a["id"],
                    },
                )
            ).json()
            assert b["subject"] == "Re: Lock"
            p = await (await c.get("/messages?limit=1", headers=AUTH)).json()
            assert p["messages"] == [a] and p["next_cursor"]
            p = await (
                await c.get("/messages?cursor=" + p["next_cursor"], headers=AUTH)
            ).json()
            assert p["messages"] == [b] and p["next_cursor"] is None
            url = "/messages?cursor=" + p["cursor"]
            assert (await (await c.get(url, headers=AUTH)).json()) == dict(
                p, messages=[]
            )
            assert (
                await c.post("/_mock/advance", headers=CTRL, json={"seconds": -1})
            ).status == 422
            await c.post("/_mock/advance", headers=CTRL, json={"seconds": 60})
            d = await (
                await c.post(
                    "/_mock/inbound", headers=CTRL, json=dict(MAIL, in_reply_to=b["id"])
                )
            ).json()
            assert d["date"] > a["date"] and d["thread_id"] == a["thread_id"]
            assert d["headers"]["references"] == [
                a["headers"]["message_id"],
                b["headers"]["message_id"],
            ]
            assert (await (await c.get(url, headers=AUTH)).json())["messages"] == [d]

    asyncio.run(run())
