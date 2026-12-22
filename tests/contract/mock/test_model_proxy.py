"""The mock's OpenAI-compatible proxy, checked against a recording upstream double."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp
import openai
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pydantic import BaseModel

from dwelly.core.config import MockSettings
from dwelly.mock.mailbox import MockMailbox
from dwelly.mock.model_proxy import ALLOWED_MODELS
from dwelly.mock.server import create_app
from dwelly.model.client import ModelClient, ModelError

API_KEY = "test-key"
UPSTREAM_KEY = "sk-ant-very-secret-123"
CHAT = "/v1/chat/completions"
HAIKU = "anthropic/claude-haiku-5.5"


@dataclass
class Upstream:
    """Records what the proxy sends and answers with a canned reply."""

    status: int = 200
    reply: dict[str, Any] = field(
        default_factory=lambda: {
            "id": "msg_1",
            "object": "chat.completion",
            "model": "claude-haiku-5-5",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "hi"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 200},
        }
    )
    seen: list[tuple[dict[str, str], dict[str, Any]]] = field(default_factory=list)
    raw: bytes | None = None  # answer with these bytes instead of JSON
    delay_s: float = 0

    async def handle(self, request: web.Request) -> web.Response:
        self.seen.append((dict(request.headers), await request.json()))
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if self.raw is not None:
            return web.Response(body=self.raw, status=self.status)
        return web.json_response(self.reply, status=self.status)


@dataclass
class Env:
    url: str
    upstream: Upstream
    state_dir: Path
    http: aiohttp.ClientSession

    async def chat(
        self,
        body: dict[str, Any],
        key: str = API_KEY,
        headers: dict[str, str] | None = None,
    ) -> aiohttp.ClientResponse:
        response = await self.http.post(
            self.url + CHAT,
            json=body,
            headers={"Authorization": f"Bearer {key}", **(headers or {})},
        )
        await response.read()  # release the connection
        return response

    @property
    def jsonl(self) -> Path:
        return self.state_dir / "mock" / "model_calls.jsonl"


def ask(model: str = HAIKU, **extra: Any) -> dict[str, Any]:
    return {"model": model, "messages": [{"role": "user", "content": "hello"}], **extra}


@asynccontextmanager
async def proxy_env(
    tmp_path: Path,
    mailbox: MockMailbox,
    upstream: Upstream | None = None,
    max_usd: float = 5,
    state_dir: Path | None = None,
    session: aiohttp.ClientSession | None = None,
    upstream_url: str | None = None,
) -> AsyncIterator[Env]:
    upstream = upstream or Upstream()
    double = web.Application()
    double.add_routes([web.post("/v1/chat/completions", upstream.handle)])
    async with TestServer(double) as upstream_server:
        settings = MockSettings(
            api_key=API_KEY,
            control_key="test-control",
            ANTHROPIC_API_KEY=UPSTREAM_KEY,
            upstream_url=upstream_url
            or str(upstream_server.make_url("/v1/chat/completions")),
            DWELLY_STATE_DIR=state_dir or tmp_path,
            max_usd=max_usd,
        )
        app = create_app(settings, mailbox, mailbox.clock, session)
        async with TestServer(app) as server, aiohttp.ClientSession() as http:
            yield Env(str(server.make_url("")).rstrip("/"), upstream, tmp_path, http)


async def test_models_lists_the_allowed_ids(
    tmp_path: Path, mailbox: MockMailbox
) -> None:
    async with proxy_env(tmp_path, mailbox) as env:
        response = await env.http.get(
            env.url + "/v1/models", headers={"Authorization": f"Bearer {API_KEY}"}
        )
        body = await response.json()
    assert response.status == 200
    assert body["object"] == "list"
    ids = [item["id"] for item in body["data"]]
    assert len(ids) == 13
    assert ids == list(ALLOWED_MODELS)
    assert "anthropic/claude-sonnet-5.5" in ids and "z-ai/glm-5.4" in ids


async def test_wrong_key_is_401_and_nothing_is_forwarded(
    tmp_path: Path, mailbox: MockMailbox
) -> None:
    async with proxy_env(tmp_path, mailbox) as env:
        response = await env.chat(ask(), key="nope")
        models = await env.http.get(env.url + "/v1/models")
        await models.read()
    assert response.status == 401
    assert models.status == 401
    assert env.upstream.seen == []


@pytest.mark.parametrize(
    ("model", "upstream_model"),
    [
        ("anthropic/claude-haiku-5.5", "claude-haiku-5-5"),
        ("anthropic/claude-sonnet-5.5", "claude-sonnet-5-5"),
        ("anthropic/claude-opus-5.5", "claude-opus-5-5"),
        ("openai/gpt-5.6-terra", "claude-haiku-5-5"),
        ("google/gemma-4-31b-it", "claude-haiku-5-5"),
    ],
)
async def test_model_mapping(
    tmp_path: Path, mailbox: MockMailbox, model: str, upstream_model: str
) -> None:
    async with proxy_env(tmp_path, mailbox) as env:
        response = await env.chat(ask(model))
        assert response.status == 200
    assert env.upstream.seen[0][1]["model"] == upstream_model


async def test_substitution_is_logged(
    tmp_path: Path, mailbox: MockMailbox, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    async with proxy_env(tmp_path, mailbox) as env:
        await env.chat(ask("openai/gpt-5.6-luna"))
    text = caplog.text
    assert "substitut" in text.lower()
    assert "openai/gpt-5.6-luna" in text


async def test_sampling_params_dropped_other_fields_forwarded(
    tmp_path: Path, mailbox: MockMailbox
) -> None:
    extra = {
        "temperature": 0.2,
        "top_p": 0.9,
        "max_tokens": 50,
        "tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}],
        "response_format": {"type": "json_schema", "json_schema": {"name": "x"}},
    }
    async with proxy_env(tmp_path, mailbox) as env:
        await env.chat(ask(**extra))
    sent = env.upstream.seen[0][1]
    assert "temperature" not in sent and "top_p" not in sent
    assert sent["messages"] == ask()["messages"]
    for name in ("max_tokens", "tools", "response_format"):
        assert sent[name] == extra[name]


@pytest.mark.parametrize("model", ["gpt-4o", "decisions/other", None])
async def test_unknown_model_is_400_model_not_allowed(
    tmp_path: Path, mailbox: MockMailbox, model: str | None
) -> None:
    body = ask()
    if model is None:
        del body["model"]
    else:
        body["model"] = model
    async with proxy_env(tmp_path, mailbox) as env:
        response = await env.chat(body)
        error = (await response.json())["error"]
    assert response.status == 400
    assert error["code"] == "model_not_allowed"
    assert set(error) == {"message", "type", "code"}
    assert env.upstream.seen == []


async def test_response_unchanged_with_call_id(
    tmp_path: Path, mailbox: MockMailbox
) -> None:
    async with proxy_env(tmp_path, mailbox) as env:
        first = await env.chat(ask())
        second = await env.chat(ask())
        assert await first.json() == env.upstream.reply
    ids = {first.headers["X-Sim-Call-Id"], second.headers["X-Sim-Call-Id"]}
    assert len(ids) == 2


async def test_upstream_gets_only_the_upstream_key(
    tmp_path: Path, mailbox: MockMailbox
) -> None:
    async with proxy_env(tmp_path, mailbox) as env:
        await env.chat(
            ask(),
            headers={"Cookie": "session=abc", "X-Custom": "leak", "X-Api-Key": API_KEY},
        )
    headers, body = env.upstream.seen[0]
    lowered = {name.lower(): value for name, value in headers.items()}
    assert lowered["authorization"] == f"Bearer {UPSTREAM_KEY}"
    assert (
        "cookie" not in lowered
        and "x-custom" not in lowered
        and "x-api-key" not in lowered
    )
    assert API_KEY not in json.dumps(headers) + json.dumps(body)


async def test_call_log_has_tokens_cost_latency(
    tmp_path: Path, mailbox: MockMailbox
) -> None:
    async with proxy_env(tmp_path, mailbox) as env:
        response = await env.chat(ask("anthropic/claude-sonnet-5.5"))
    lines = env.jsonl.read_text().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["id"] == response.headers["X-Sim-Call-Id"]
    assert row["model"] == "anthropic/claude-sonnet-5.5"
    assert row["upstream_model"] == "claude-sonnet-5-5"
    assert (row["prompt_tokens"], row["completion_tokens"]) == (1000, 200)
    # Sonnet: 2 $/MTok in, 10 $/MTok out
    assert row["cost_usd"] == pytest.approx(1000 * 2e-6 + 200 * 10e-6)
    assert row["latency_ms"] >= 0


async def test_usd_cap_refuses_further_calls(
    tmp_path: Path, mailbox: MockMailbox
) -> None:
    # one Haiku call costs 1000*0.1e-6 + 200*0.5e-6 = 0.0002 USD
    async with proxy_env(tmp_path, mailbox, max_usd=0.00015) as env:
        first = await env.chat(ask())
        second = await env.chat(ask())
        error = (await second.json())["error"]
    assert first.status == 200
    assert second.status == 429
    assert error["code"] == "budget_exceeded"
    assert len(env.upstream.seen) == 1
    assert len(env.jsonl.read_text().splitlines()) == 1


async def test_upstream_error_is_sanitised_and_key_never_leaks(
    tmp_path: Path, mailbox: MockMailbox, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    upstream = Upstream(
        status=401, reply={"error": {"message": f"bad key {UPSTREAM_KEY}"}}
    )
    async with proxy_env(tmp_path, mailbox, upstream) as env:
        response = await env.chat(ask())
        text = await response.text()
    assert response.status == 502
    assert json.loads(text)["error"]["code"] == "upstream_error"
    assert UPSTREAM_KEY not in text
    assert UPSTREAM_KEY not in caplog.text


async def test_upstream_key_not_in_logs_or_jsonl_on_success(
    tmp_path: Path, mailbox: MockMailbox, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with proxy_env(tmp_path, mailbox) as env:
        await env.chat(ask())
    assert UPSTREAM_KEY not in caplog.text
    assert UPSTREAM_KEY not in env.jsonl.read_text()


async def test_decisions_is_501_in_spec_shape(
    tmp_path: Path, mailbox: MockMailbox
) -> None:
    async with proxy_env(tmp_path, mailbox) as env:
        response = await env.http.post(
            env.url + "/v1/decisions",
            json={},
            headers={"Authorization": f"Bearer {API_KEY}"},
        )
        body = await response.json()
    assert response.status == 501
    assert body["error"]["code"] == "not_implemented"


class Answer(BaseModel):
    answer: int


class Lookup(BaseModel):
    """Look something up."""

    q: str


TOOLS = [openai.pydantic_function_tool(Lookup)]
MESSAGES: list[dict[str, Any]] = [{"role": "user", "content": "go"}]


@asynccontextmanager
async def model_client(env: Env) -> AsyncIterator[ModelClient]:
    client = ModelClient(env.url, API_KEY, HAIKU)
    try:
        yield client
    finally:
        await client.aclose()


def reply_with(message: dict[str, Any]) -> Upstream:
    upstream = Upstream()
    upstream.reply["choices"][0]["message"] = message
    return upstream


def tool_call_message() -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "Lookup", "arguments": '{"q": "cat"}'},
            }
        ],
    }


async def test_model_client_json_returns_the_model_and_records(
    tmp_path: Path, mailbox: MockMailbox
) -> None:
    upstream = reply_with({"role": "assistant", "content": '{"answer": 4}'})
    async with (
        proxy_env(tmp_path, mailbox, upstream) as env,
        model_client(env) as client,
    ):
        value, record = await client.json("math", Answer, MESSAGES)
    assert value == Answer(answer=4)
    sent = upstream.seen[0][1]
    assert "tools" not in sent
    schema_format = sent["response_format"]
    assert schema_format["type"] == "json_schema"
    assert schema_format["json_schema"]["strict"] is True
    assert schema_format["json_schema"]["schema"]["additionalProperties"] is False
    assert record.purpose == "math"
    assert record.model == HAIKU
    assert record.call_id.startswith("model-")
    assert (record.prompt_tokens, record.completion_tokens) == (1000, 200)
    assert record.latency_ms >= 0
    # the record is exactly what was sent (the proxy only maps the model id)
    assert record.request == {**sent, "model": HAIKU}
    assert record.request["response_format"]["json_schema"]["strict"] is True
    assert record.response["choices"][0]["message"]["content"] == '{"answer": 4}'
    assert json.loads(env.jsonl.read_text())["id"] == record.call_id


async def test_model_client_tools_returns_typed_tool_calls(
    tmp_path: Path, mailbox: MockMailbox
) -> None:
    upstream = reply_with(tool_call_message())
    async with (
        proxy_env(tmp_path, mailbox, upstream) as env,
        model_client(env) as client,
    ):
        message, record = await client.tools("plan", MESSAGES, TOOLS)
    (call,) = message.tool_calls
    assert call.id == "call_1"
    assert call.function.name == "Lookup"
    assert call.function.parsed_arguments == Lookup(q="cat")
    sent_tool = upstream.seen[0][1]["tools"][0]
    assert sent_tool["function"]["strict"] is True
    assert upstream.seen[0][1]["parallel_tool_calls"] is False  # one effect per step
    assert sent_tool["function"]["parameters"]["additionalProperties"] is False
    assert record.request == {**upstream.seen[0][1], "model": HAIKU}
    assert record.request["tools"][0]["function"]["strict"] is True
    assert record.purpose == "plan"
    assert record.call_id.startswith("model-")
    assert record.response["choices"][0]["message"]["tool_calls"][0]["id"] == "call_1"


@pytest.mark.parametrize(
    "message",
    [
        {"role": "assistant", "content": None, "refusal": "I cannot"},
        {"role": "assistant", "content": None},
        {"role": "assistant", "content": "not json at all"},
        {"role": "assistant", "content": '{"answer": "four"}'},
    ],
    ids=["refusal", "no-content", "invalid-json", "wrong-type"],
)
async def test_model_client_json_failure_is_a_model_error(
    tmp_path: Path, mailbox: MockMailbox, message: dict[str, Any]
) -> None:
    async with (
        proxy_env(tmp_path, mailbox, reply_with(message)) as env,
        model_client(env) as client,
    ):
        with pytest.raises(ModelError) as caught:
            await client.json("math", Answer, MESSAGES)
    assert "math" in str(caught.value)
    assert "four" not in str(caught.value) and "not json" not in str(caught.value)
    record = caught.value.record  # the call is kept even when its output is unusable
    assert record is not None and record.purpose == "math" and record.call_id


async def test_model_client_does_not_retry_failed_calls(
    tmp_path: Path, mailbox: MockMailbox
) -> None:
    upstream = Upstream(status=500, reply={"error": {"type": "api_error"}})
    async with (
        proxy_env(tmp_path, mailbox, upstream) as env,
        model_client(env) as client,
    ):
        with pytest.raises(openai.APIStatusError) as caught:
            await client.json("x", Answer, MESSAGES)
    assert caught.value.status_code == 502
    assert len(upstream.seen) == 1


async def test_jsonl_write_failure_still_returns_the_reply(
    tmp_path: Path, mailbox: MockMailbox, caplog: pytest.LogCaptureFixture
) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    async with proxy_env(tmp_path, mailbox, state_dir=blocker) as env:
        response = await env.chat(ask())
        body = await response.json()
    assert response.status == 200
    assert body == env.upstream.reply
    assert "model_calls.jsonl" in caplog.text
    assert UPSTREAM_KEY not in caplog.text


def failing_upstreams() -> list[Any]:
    return [
        pytest.param(Upstream(status=200, raw=b"<html>not json</html>"), id="not-json"),
        pytest.param(
            Upstream(status=401, reply={"error": {"message": UPSTREAM_KEY}}), id="401"
        ),
        pytest.param(Upstream(status=500, raw=UPSTREAM_KEY.encode()), id="500"),
    ]


@pytest.mark.parametrize("upstream", failing_upstreams())
async def test_failing_upstream_is_502_and_never_leaks(
    tmp_path: Path,
    mailbox: MockMailbox,
    caplog: pytest.LogCaptureFixture,
    upstream: Upstream,
) -> None:
    caplog.set_level(logging.DEBUG)
    async with proxy_env(tmp_path, mailbox, upstream) as env:
        response = await env.chat(ask())
        text = await response.text()
    assert response.status == 502
    assert json.loads(text)["error"]["code"] == "upstream_error"
    assert UPSTREAM_KEY not in text + caplog.text
    assert not env.jsonl.exists()


async def test_upstream_error_type_is_logged_without_message(
    tmp_path: Path, mailbox: MockMailbox, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    upstream = Upstream(
        status=400,
        reply={"error": {"type": "invalid_request_error", "message": "secret words"}},
    )
    async with proxy_env(tmp_path, mailbox, upstream) as env:
        await env.chat(ask())
    assert "invalid_request_error" in caplog.text
    assert "secret words" not in caplog.text


async def test_upstream_transport_error_is_502(
    tmp_path: Path, mailbox: MockMailbox, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with proxy_env(
        tmp_path, mailbox, upstream_url="http://127.0.0.1:1/v1/chat/completions"
    ) as env:
        response = await env.chat(ask())
        text = await response.text()
    assert response.status == 502
    assert json.loads(text)["error"]["code"] == "upstream_error"
    assert UPSTREAM_KEY not in text + caplog.text


async def test_upstream_timeout_is_502(tmp_path: Path, mailbox: MockMailbox) -> None:
    upstream = Upstream(delay_s=1)
    async with (
        aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=0.05)) as session,
        proxy_env(tmp_path, mailbox, upstream, session=session) as env,
    ):
        response = await env.chat(ask())
        body = await response.json()
    assert response.status == 502
    assert body["error"]["code"] == "upstream_error"


async def test_streaming_is_refused(tmp_path: Path, mailbox: MockMailbox) -> None:
    async with proxy_env(tmp_path, mailbox) as env:
        response = await env.chat(ask(stream=True))
        error = (await response.json())["error"]
    assert response.status == 400
    assert error["code"] == "streaming_not_supported"
    assert env.upstream.seen == []


@pytest.mark.parametrize("payload", [b"not json", b"[1, 2]", b"\xff\xfe"])
async def test_invalid_body_is_400(
    tmp_path: Path, mailbox: MockMailbox, payload: bytes
) -> None:
    async with proxy_env(tmp_path, mailbox) as env:
        response = await env.http.post(
            env.url + CHAT, data=payload, headers={"Authorization": f"Bearer {API_KEY}"}
        )
        error = (await response.json())["error"]
    assert response.status == 400
    assert error["code"] == "invalid_body"
    assert env.upstream.seen == []
