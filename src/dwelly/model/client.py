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

    The message names the purpose and the reason, never the model's text. `record` is the
    paid call behind it (None when no call was made), so the caller can still store it.
    """

    def __init__(
        self, purpose: str, reason: str, record: CallRecord | None = None
    ) -> None:
        super().__init__(f"{purpose}: {reason}")
        self.purpose = purpose
        self.reason = reason
        self.record = record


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

    async def list_models(self) -> list[str]:
        """`GET /v1/models`: the model ids the key accepts (used by `dwelly check`)."""
        page = await self.client.models.list()
        return [model.id for model in page.data]

    async def json[T: BaseModel](
        self, purpose: str, output: type[T], messages: Messages
    ) -> tuple[T, CallRecord]:
        """Strict structured output, parsed into `output`.

        Raises `ModelError` for a refusal, empty content or output that fails the schema;
        transport and API errors from the `openai` SDK pass through.
        """
        completion, record = await self.call(
            purpose,
            messages,
            invalid="output does not match the schema",
            response_format=output,
        )
        message = completion.choices[0].message
        if message.refusal:
            raise ModelError(purpose, "the model refused", record)
        if message.parsed is None:
            raise ModelError(purpose, "the model returned no content", record)
        return message.parsed, record

    async def tools(
        self, purpose: str, messages: Messages, tools: list[Any]
    ) -> tuple[ParsedChatCompletionMessage[Any], CallRecord]:
        """One step of a tool loop; `tools` come from `openai.pydantic_function_tool(ArgsModel)`.

        Returns the assistant message (text and/or parsed tool calls). `ModelError` when tool
        arguments do not match their schema. One tool call per reply (`parallel_tool_calls=False`):
        a step is one decision, and the next one sees its result.
        """
        completion, record = await self.call(
            purpose,
            messages,
            invalid="tool arguments do not match the schema",
            tools=tools,
            parallel_tool_calls=False,
        )
        return completion.choices[0].message, record

    async def call(
        self, purpose: str, messages: Messages, invalid: str, **options: Any
    ) -> tuple[ParsedChatCompletion[Any], CallRecord]:
        """Send one request through the SDK and build its `CallRecord` (id from the proxy's header).

        A reply that does not parse into the requested types raises `ModelError(invalid)` that
        carries the record: the call was paid for and must still be stored.
        """
        started = time.perf_counter()
        raw = await self.client.chat.completions.with_raw_response.parse(
            model=self.model, messages=messages, **options
        )
        latency_ms = round((time.perf_counter() - started) * 1000)
        try:
            completion = raw.parse()
        except ValidationError:
            record = self.record_of(purpose, raw, None, latency_ms)
            raise ModelError(purpose, invalid, record) from None
        record = self.record_of(purpose, raw, completion.usage, latency_ms)
        with log_context(call_id=record.call_id):
            logger.debug(
                "model %s model=%s tokens=%d/%d in %dms",
                purpose,
                self.model,
                record.prompt_tokens,
                record.completion_tokens,
                latency_ms,
            )
        return completion, record

    def record_of(
        self, purpose: str, raw: Any, usage: Any, latency_ms: int
    ) -> CallRecord:
        """The `CallRecord` of a raw response; without parsed usage the raw body's own counts are used."""
        body = raw.http_response.json()
        if usage is not None:
            prompt, completion_tokens = usage.prompt_tokens, usage.completion_tokens
        else:
            raw_usage = body.get("usage") or {}
            prompt = raw_usage.get("prompt_tokens", 0)
            completion_tokens = raw_usage.get("completion_tokens", 0)
        return CallRecord(
            call_id=raw.headers.get(CALL_ID_HEADER, ""),
            purpose=purpose,
            model=self.model,
            request=json.loads(raw.http_response.request.content),
            response=body,
            prompt_tokens=prompt,
            completion_tokens=completion_tokens,
            latency_ms=latency_ms,
        )
