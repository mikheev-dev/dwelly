"""The mock's OpenAI-compatible proxy: checks the model, forwards to Anthropic, logs cost.

The agent's `ModelClient` talks to it as to the live model server; only the mock holds the real
Anthropic key. A running cost counter caps spending (`MockSettings.max_usd`).
"""

import asyncio
import json
import logging
import secrets
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from dwelly.core.config import MockSettings
from dwelly.core.log import log_context

logger = logging.getLogger(__name__)

ALLOWED_MODELS = (
    "anthropic/claude-sonnet-5.5",
    "anthropic/claude-haiku-5.5",
    "anthropic/claude-opus-5.5",
    "openai/gpt-5.6-terra",
    "openai/gpt-5.6-luna",
    "google/gemini-4-hydrogen",
    "google/gemini-3.8-flash",
    "deepseek/deepseek-v4.1-flash",
    "moonshotai/kimi-k3.1-pro",
    "z-ai/glm-5.4",
    "z-ai/glm-5.3-flash",
    "qwen/qwen4-35b-a3b",
    "google/gemma-4-31b-it",
)

HAIKU = "claude-haiku-5-5"
# allowed id -> Anthropic model; every other allowed id is served by Haiku
MAPPED_MODELS = {
    "anthropic/claude-haiku-5.5": HAIKU,
    "anthropic/claude-sonnet-5.5": "claude-sonnet-5-5",
    "anthropic/claude-opus-5.5": "claude-opus-5-5",
}
# Anthropic model -> USD per million tokens (input, output)
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-opus-5-5": (4.0, 20.0),
}
DROPPED_PARAMS = ("temperature", "top_p")
UPSTREAM_TIMEOUT_S = 300


def openai_error(status: int, code: str, message: str, kind: str) -> web.Response:
    """An error body in OpenAI's shape (not the mailbox API's), so the SDK parses it."""
    body = {"error": {"message": message, "type": kind, "code": code}}
    return web.json_response(body, status=status)


def cost_usd(upstream_model: str, prompt_tokens: int, completion_tokens: int) -> float:
    """Price of one call from `PRICES`."""
    price_in, price_out = PRICES[upstream_model]
    return (prompt_tokens * price_in + completion_tokens * price_out) / 1_000_000


def call_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    """Estimated USD of one call by its allowed id (other ids are priced as Haiku, as the mock serves them)."""
    return cost_usd(MAPPED_MODELS.get(model, HAIKU), prompt_tokens, completion_tokens)


@dataclass(frozen=True)
class Usage:
    """Token counts of one upstream answer."""

    prompt_tokens: int
    completion_tokens: int

    @classmethod
    def from_body(cls, body: Any) -> Usage:
        """Read `usage` from a decoded body; missing or odd values count as 0."""
        usage = body.get("usage") if isinstance(body, dict) else None
        usage = usage if isinstance(usage, dict) else {}
        return cls(
            int(usage.get("prompt_tokens") or 0),
            int(usage.get("completion_tokens") or 0),
        )


class ModelProxy:
    """Routes `/v1/models`, `/v1/chat/completions` and `/v1/decisions` for one mock.

    State: a call counter and the total USD spent, so it lives as long as the mock process.
    Each call is also appended to `state_dir/mock/model_calls.jsonl`.
    """

    def __init__(
        self, settings: MockSettings, session: aiohttp.ClientSession | None = None
    ) -> None:
        self.settings = settings
        self.upstream_key = settings.upstream_key()  # ConfigError when missing
        self.session = session
        self.run_token = secrets.token_hex(2)
        self.calls = 0
        self.total_usd = 0.0
        self.usd_by_model: dict[str, float] = {}
        self.log_path = settings.state_dir / "mock" / "model_calls.jsonl"

    def routes(self) -> list[web.RouteDef]:
        """The proxy's routes, for `MockServer.build`."""
        return [
            web.get("/v1/models", self.models),
            web.post("/v1/chat/completions", self.chat),
            web.post("/v1/decisions", self.decisions),
        ]

    async def lifespan(self, app: web.Application) -> AsyncIterator[None]:
        """App cleanup context: open the upstream session at start (unless given) and close it at stop."""
        owned = self.session is None
        if self.session is None:
            self.session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=UPSTREAM_TIMEOUT_S)
            )
        try:
            yield
        finally:
            if owned and self.session is not None:
                await self.session.close()

    async def models(self, request: web.Request) -> web.Response:
        data = [{"id": name, "object": "model"} for name in ALLOWED_MODELS]
        return web.json_response({"object": "list", "data": data})

    async def decisions(self, request: web.Request) -> web.Response:
        return openai_error(
            501,
            "not_implemented",
            "Decision models are not available in the mock.",
            "api_error",
        )

    async def chat(self, request: web.Request) -> web.Response:
        """Validate the request (model allowed, no streaming, budget left), then `forward` it."""
        try:
            body = await request.json()
        except json.JSONDecodeError, UnicodeDecodeError:
            body = None
        if not isinstance(body, dict):
            return openai_error(
                400,
                "invalid_body",
                "Body must be a JSON object.",
                "invalid_request_error",
            )
        model = body.get("model")
        if model not in ALLOWED_MODELS:
            return openai_error(
                400,
                "model_not_allowed",
                "This model is not allowed for this key.",
                "invalid_request_error",
            )
        if body.get("stream"):
            return openai_error(
                400,
                "streaming_not_supported",
                "The mock does not stream.",
                "invalid_request_error",
            )
        if self.total_usd >= self.settings.max_usd:
            return openai_error(
                429,
                "budget_exceeded",
                "The mock's USD cap is reached.",
                "insufficient_quota",
            )
        self.calls += 1
        call_id = f"model-{self.run_token}-{self.calls:04d}"
        with log_context(call_id=call_id):
            return await self.forward(call_id, model, body)

    async def forward(
        self, call_id: str, model: str, body: dict[str, Any]
    ) -> web.Response:
        """Send the request to Anthropic under the mapped model; any failure becomes a 502.

        Adds `X-Sim-Call-Id` to the answer, the id the agent stores with its call record.
        """
        upstream_model = MAPPED_MODELS.get(model, HAIKU)
        if model not in MAPPED_MODELS:
            logger.info("substituting %s with %s", model, upstream_model)
        payload = {
            name: value for name, value in body.items() if name not in DROPPED_PARAMS
        }
        payload["model"] = upstream_model
        started = time.perf_counter()
        try:
            raw, status = await self.post_upstream(payload)
        except (aiohttp.ClientError, TimeoutError) as error:
            logger.warning("upstream transport error: %s", type(error).__name__)
            return openai_error(
                502, "upstream_error", "The upstream request failed.", "api_error"
            )
        latency_ms = (time.perf_counter() - started) * 1000
        if status != 200:
            logger.warning(
                "upstream answered status %d %s", status, describe_upstream_error(raw)
            )
            return openai_error(
                502,
                "upstream_error",
                f"The upstream answered status {status}.",
                "api_error",
            )
        try:
            usage = Usage.from_body(json.loads(raw))
        except json.JSONDecodeError, ValueError:
            logger.warning("upstream body is not JSON")
            return openai_error(
                502, "upstream_error", "The upstream body is not JSON.", "api_error"
            )
        cost = cost_usd(upstream_model, usage.prompt_tokens, usage.completion_tokens)
        self.total_usd += cost
        self.usd_by_model[upstream_model] = (
            self.usd_by_model.get(upstream_model, 0.0) + cost
        )
        await self.record(call_id, model, upstream_model, usage, cost, latency_ms)
        return web.Response(
            body=raw,
            content_type="application/json",
            headers={"X-Sim-Call-Id": call_id},
        )

    async def post_upstream(self, payload: dict[str, Any]) -> tuple[bytes, int]:
        """POST to the upstream with the real key; returns the raw body and status."""
        if self.session is None:
            raise RuntimeError("the proxy session starts with the app")
        headers = {"Authorization": f"Bearer {self.upstream_key}"}
        async with self.session.post(
            self.settings.upstream_url, json=payload, headers=headers
        ) as response:
            return await response.read(), response.status

    async def record(
        self,
        call_id: str,
        model: str,
        upstream_model: str,
        usage: Usage,
        cost: float,
        latency_ms: float,
    ) -> None:
        """Log the call and append it to the JSONL file; a file error is logged, not raised."""
        row = {
            "id": call_id,
            "model": model,
            "upstream_model": upstream_model,
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens,
            "cost_usd": cost,
            "total_usd": self.total_usd,
            "latency_ms": round(latency_ms),
        }
        logger.info(
            "model %s -> %s tokens=%d/%d cost=$%.4f total=$%.4f in %.0fms",
            model,
            upstream_model,
            usage.prompt_tokens,
            usage.completion_tokens,
            cost,
            self.total_usd,
            latency_ms,
        )
        try:
            await asyncio.to_thread(append_line, self.log_path, json.dumps(row))
        except OSError:
            logger.exception("could not write %s", self.log_path)


def describe_upstream_error(raw: bytes) -> str:
    """The upstream's error type and code only; never its message or body."""
    try:
        error = json.loads(raw).get("error")
    except ValueError, AttributeError:
        return ""
    if not isinstance(error, dict):
        return ""
    parts = [
        f"{name}={error[name]}"
        for name in ("type", "code")
        if isinstance(error.get(name), str)
    ]
    return " ".join(parts)


def append_line(path: Path, line: str) -> None:
    """Append one line, creating folders; blocking, so call it through `asyncio.to_thread`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
