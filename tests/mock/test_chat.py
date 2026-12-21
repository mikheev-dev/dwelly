import asyncio
import json

from aiohttp.test_utils import TestClient, TestServer

from dwelly.mock.chat import MODELS
from dwelly.mock.server import application
from tests.mock.test_mailbox import AUTH, MAIL


def test_script() -> None:
    async def run() -> None:
        async with TestClient(TestServer(application("mail", "control"))) as c:
            url = "/v1/chat/completions"
            data = {"mail": dict(MAIL, text="lock"), "candidates": []}
            body = {
                "messages": [{"role": "user", "content": json.dumps(data)}],
                "model": "other",
                "response_format": {},
            }
            assert (await c.post(url, headers=AUTH, json=body)).status == 400
            body["model"] = MODELS[0]
            result = await (await c.post(url, headers=AUTH, json=body)).json()
            assert (
                json.loads(result["choices"][0]["message"]["content"])["issues"][0][
                    "topic"
                ]
                == "lock"
            )
            del body["response_format"]
            body["messages"][0]["content"] = json.dumps(
                {
                    "history": [{"action": "", "id": "m"}],
                    "instruction": "",
                    "topic": "lock",
                }
            )
            for name in ("read_history", "ask_access"):
                r = await c.post(url, headers=AUTH, json=body)
                assert r.headers["X-Sim-Call-Id"]
                reply = (await r.json())["choices"][0]["message"]
                call = reply["tool_calls"][0]
                assert call["function"]["name"] == name
                body["messages"].extend(
                    [
                        reply,
                        {"role": "tool", "tool_call_id": call["id"], "content": "ok"},
                    ]
                )

    asyncio.run(run())


def test_distinct_issues() -> None:
    from dwelly.mock.chat import classify

    single = classify(
        {
            "mail": {
                "text": "I dispute a payment on my latest statement. Can you check the charge?"
            },
            "candidates": [],
        }
    )
    assert [i["topic"] for i in single["issues"]] == ["dispute"]
    mixed = classify(
        {"mail": {"text": "The lock is broken. May I keep a cat?"}, "candidates": []}
    )
    assert {i["topic"]: i["excerpt"] for i in mixed["issues"]} == {
        "lock": "The lock is broken.",
        "pet": "May I keep a cat?",
    }
