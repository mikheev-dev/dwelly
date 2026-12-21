"""Small deterministic transcripts for the example mailbox."""

import asyncio
import json
import logging
import os
import re
import secrets

import aiohttp
from aiohttp import web
from pydantic import ValidationError

from . import transport
from .budget import MODEL, RATES, Budget
from .mailbox import Mailbox
from .models import ChatCompletionRequest, Record

MODELS = ["anthropic/claude-haiku-5.5", "anthropic/claude-sonnet-5.5"]
log = logging.getLogger(__name__)


def failure(status: int, code: str) -> web.Response:
    return web.json_response(
        {"error": {"type": "request_error", "message": code, "code": code}},
        status=status,
    )


def classify(data: Record) -> Record:
    m = data["mail"]
    # First matching fixture wins within one sentence. A dispute mentioning
    # a statement is still one request.
    terms = {
        "flood": r"flood|water through",
        "dispute": r"disput",
        "pet": r"\b(cat|pet)\b",
        "lock": r"lock|keyline",
        "statement": r"statement",
        "reference": r"reference",
    }
    topics = {}
    for sentence in re.split(r"(?<=[.!?])\s+", m["text"]):
        topic = next(
            (
                k
                for k, pattern in terms.items()
                if re.search(pattern, sentence, re.IGNORECASE)
            ),
            None,
        )
        if topic:
            topics.setdefault(topic, sentence)
    candidates = data["candidates"]
    if not topics:
        topics = {candidates[0]["topic"] if candidates else "other": m["text"]}
    issues = []
    for topic in topics:
        match = next((c["id"] for c in candidates if c["topic"] == topic), 0)
        urgency = {"lock": "urgent", "flood": "emergency"}.get(topic, "routine")
        issues.append(
            {
                "topic": topic,
                "case_id": match,
                "urgency": urgency,
                "excerpt": m["text"] if len(topics) == 1 else topics[topic],
                "review": topic in ("dispute", "other"),
            }
        )
    return {"issues": issues}


def choose(data: Record, looked: bool) -> str:
    if data["instruction"]:
        return "staff_reply"
    if not looked:
        return "read_history"
    history = data["history"]
    actions = [m["action"] for m in history if m["action"]]
    if history[-1]["action"]:
        return "resolve" if actions[-1] in ("notify", "refuse") else "wait_for"
    if data["topic"] == "reference":
        return "refuse"
    if data["topic"] == "pet":
        return "notify" if actions else "ask_owner"
    if data["topic"] == "lock":
        for action in [
            "ask_access",
            "request_quote",
            "request_approval",
            "authorize",
            "notify",
        ]:
            if action not in actions:
                return action
    return "hand_over"


def scripted(body: Record) -> Record:
    messages = body["messages"]
    data = json.loads(next(m["content"] for m in messages if m["role"] == "user"))
    if "response_format" in body:
        return {"role": "assistant", "content": json.dumps(classify(data))}
    looked = messages[-1]["role"] == "tool"
    if looked and messages[-1]["tool_call_id"] != messages[-2]["tool_calls"][0]["id"]:
        raise ValueError("tool id")
    name = choose(data, looked)
    reasons = {
        "resolve": "Final update delivered. No outstanding requests.",
        "wait_for": "Awaiting an answer to the latest agency request.",
        "hand_over": "Staff need to review this request and choose a response.",
    }
    args = {
        "reason": reasons.get(name, name.replace("_", " ")),
        "source": data["history"][-1]["id"],
    }
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_" + secrets.token_hex(4),
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
        ],
    }


class Chat:
    def __init__(
        self, box: Mailbox, scenario: str, provider: tuple[str, Budget] | None = None
    ) -> None:
        self.provider = provider
        self.mapping = dict(
            zip(
                MODELS,
                [
                    os.getenv("MOCK_TRIAGE_MODEL", MODEL),
                    os.getenv("MOCK_CASE_MODEL", MODEL),
                ],
                strict=True,
            )
        )
        if provider and not set(self.mapping.values()) <= RATES.keys():
            raise ValueError("Unpriced Claude model")
        self.box = box
        self.scenario = scenario

    async def usage(self, request: web.Request) -> web.Response:
        return web.json_response(
            self.provider[1].totals()
            if self.provider
            else {"mode": "scripted", "calls": 0}
        )

    async def paid(self, body: Record, call: str) -> web.Response:
        assert self.provider
        key, budget = self.provider
        model = self.mapping[body["model"]]
        if any(
            not isinstance(tool, dict) or tool.get("type") != "function"
            for tool in body.get("tools", [])
        ):
            return failure(400, "only_function_tools")
        if not budget.reserve(call, model):
            return failure(429, "budget_exhausted")
        try:
            status, result = await transport.claude(key, body, model)
        except aiohttp.ClientError, TimeoutError, ValueError:
            return failure(502, "provider_unavailable")
        if status != 200:
            log.warning("Claude %s status=%d reservation retained", call, status)
            return failure(status if status >= 400 else 502, "provider_failed")
        if not budget.settle(call, result.get("usage") or {}):
            return failure(502, "unconfirmed_usage")
        return web.json_response(result, headers={"X-Sim-Call-Id": call})

    async def models(self, request: web.Request) -> web.Response:
        if self.scenario == "no-discovery":
            return failure(404, "not_found")
        return web.json_response(
            {"object": "list", "data": [{"id": m, "object": "model"} for m in MODELS]}
        )

    async def complete(self, request: web.Request) -> web.Response:
        try:
            body = ChatCompletionRequest.model_validate_json(
                await request.read()
            ).model_dump()
        except ValidationError:
            return failure(400, "invalid_request")
        if body.get("model") not in MODELS:
            return failure(400, "model_not_allowed")
        if body.get("stream"):
            return failure(501, "unsupported")
        call = secrets.token_hex(10)
        log.info("Chat %s %s", call, body["model"])
        if self.provider:
            return await self.paid(body, call)
        if self.scenario == "slow":
            await asyncio.sleep(90)
        if self.scenario == "timed" and "response_format" not in body:
            async with asyncio.timeout(30):
                while self.box.now.minute < 17 and self.box.now.hour == 9:
                    await asyncio.sleep(0.05)
        try:
            message = scripted(body)
        except ValueError, TypeError, KeyError, StopIteration, IndexError:
            return failure(400, "fixture_mismatch")
        if self.scenario == "malformed":
            message = {"role": "assistant", "content": "{"}
        result = {
            "model": body["model"],
            "id": call,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls"
                    if "tool_calls" in message
                    else "stop",
                }
            ],
        }
        if self.scenario != "no-usage":
            result["usage"] = {
                "prompt_tokens": 50,
                "completion_tokens": 12,
                "total_tokens": 62,
            }
        return web.json_response(result, headers={"X-Sim-Call-Id": call})
