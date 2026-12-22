"""The thin wrapper around `AsyncOpenAI`: the only module that calls a model."""

import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from openai import AsyncOpenAI
from openai.types.chat import ParsedChatCompletion, ParsedChatCompletionMessage
from pydantic import BaseModel, ValidationError

from dwelly.core.log import log_context

logger = logging.getLogger(__name__)

CALL_ID_HEADER = "X-Sim-Call-Id"
Messages = list[dict[str, Any]]


class ModelError(Exception):
    """The model answered, but not with usable structured output.

    The message names the purpose and the reason, never the model's text.
    """

    def __init__(self, purpose: str, reason: str) -> None:
        super().__init__(f"{purpose}: {reason}")
        self.purpose = purpose
        self.reason = reason


@dataclass(frozen=True)
class CallRecord:
    """Everything about one model call; stored in `model_calls` from phase 3."""

    call_id: str
    purpose: str
    model: str
    request: dict[str, Any]
    response: dict[str, Any]
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int


class ModelClient:
    """Model calls as the brief shows them: `AsyncOpenAI(base_url=BASE_URL + "/v1")`.

    Each call returns the result and a `CallRecord` for the caller to store (`Store.record_model_call`).
    The caller owns retries and budget; this class never retries.
    """

    def __init__(
        self, base_url: str, api_key: str, model: str, timeout_s: float = 300
    ) -> None:
        self.model = model
        self.client = AsyncOpenAI(
            base_url=base_url.rstrip("/") + "/v1",
            api_key=api_key,
            timeout=timeout_s,
            max_retries=0,  # the caller owns the retry policy; a retry is a paid call
        )

    async def aclose(self) -> None:
        """Close the HTTP client."""
        await self.client.close()

    async def json[T: BaseModel](
        self, purpose: str, output: type[T], messages: Messages
    ) -> tuple[T, CallRecord]:
        """Strict structured output, parsed into `output`.

        Raises `ModelError` for a refusal, empty content or output that fails the schema;
        transport and API errors from the `openai` SDK pass through.
        """
        try:
            completion, record = await self.call(
                purpose, messages, response_format=output
            )
        except ValidationError:
            raise ModelError(purpose, "output does not match the schema") from None
        message = completion.choices[0].message
        if message.refusal:
            raise ModelError(purpose, "the model refused")
        if message.parsed is None:
            raise ModelError(purpose, "the model returned no content")
        return message.parsed, record

    async def tools(
        self, purpose: str, messages: Messages, tools: list[Any]
    ) -> tuple[ParsedChatCompletionMessage[Any], CallRecord]:
        """One step of a tool loop; `tools` come from `openai.pydantic_function_tool(ArgsModel)`.

        Returns the assistant message (text and/or parsed tool calls). `ModelError` when tool
        arguments do not match their schema.
        """
        try:
            completion, record = await self.call(purpose, messages, tools=tools)
        except ValidationError:
            raise ModelError(
                purpose, "tool arguments do not match the schema"
            ) from None
        return completion.choices[0].message, record

    async def call(
        self, purpose: str, messages: Messages, **options: Any
    ) -> tuple[ParsedChatCompletion[Any], CallRecord]:
        """Send one request through the SDK and build its `CallRecord` (id from the proxy's header)."""
        started = time.perf_counter()
        raw = await self.client.chat.completions.with_raw_response.parse(
            model=self.model, messages=messages, **options
        )
        latency_ms = round((time.perf_counter() - started) * 1000)
        completion = raw.parse()
        usage = completion.usage
        record = CallRecord(
            call_id=raw.headers.get(CALL_ID_HEADER, ""),
            purpose=purpose,
            model=self.model,
            request=json.loads(raw.http_response.request.content),
            response=raw.http_response.json(),
            prompt_tokens=usage.prompt_tokens if usage else 0,
            completion_tokens=usage.completion_tokens if usage else 0,
            latency_ms=latency_ms,
        )
        with log_context(call_id=record.call_id):
            logger.info(
                "model %s model=%s tokens=%d/%d in %dms",
                purpose,
                self.model,
                record.prompt_tokens,
                record.completion_tokens,
                latency_ms,
            )
        return completion, record
