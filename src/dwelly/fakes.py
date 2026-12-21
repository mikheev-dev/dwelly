"""Test doubles for the agent's collaborators."""

from dataclasses import dataclass
from typing import Any

from openai.types.chat import ParsedChatCompletionMessage
from pydantic import BaseModel

from dwelly.model_client import CallRecord, Messages


@dataclass(frozen=True)
class FakeCall:
    """One ask recorded by `FakeModelClient`, for assertions in tests."""

    purpose: str
    messages: Messages
    output: type[BaseModel] | None = None
    tools: list[Any] | None = None


class FakeModelClient:
    """Same methods as `ModelClient`; answers from a script keyed by purpose.

    Scripted replies are model instances (for `json`) or `ParsedChatCompletionMessage`
    (for `tools`); an exception instance is raised. Every ask is recorded.
    """

    model = "fake"

    def __init__(self, script: dict[str, list[Any]]) -> None:
        self.script = {purpose: list(replies) for purpose, replies in script.items()}
        self.calls: list[FakeCall] = []

    async def json[T: BaseModel](
        self, purpose: str, output: type[T], messages: Messages
    ) -> tuple[T, CallRecord]:
        self.calls.append(FakeCall(purpose, messages, output=output))
        return self.next_reply(purpose), self.record(purpose, messages)

    async def tools(
        self, purpose: str, messages: Messages, tools: list[Any]
    ) -> tuple[ParsedChatCompletionMessage[Any], CallRecord]:
        self.calls.append(FakeCall(purpose, messages, tools=tools))
        return self.next_reply(purpose), self.record(purpose, messages)

    def next_reply(self, purpose: str) -> Any:
        """Pop the next scripted reply; `LookupError` when the script is empty, else raise a scripted error."""
        replies = self.script.get(purpose)
        if not replies:
            raise LookupError(f"no scripted reply left for purpose {purpose!r}")
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def record(self, purpose: str, messages: Messages) -> CallRecord:
        """A zero-cost `CallRecord` with a sequential id."""
        return CallRecord(
            call_id=f"fake-{len(self.calls):04d}",
            purpose=purpose,
            model=self.model,
            request={"messages": messages},
            response={},
            prompt_tokens=0,
            completion_tokens=0,
            latency_ms=0,
        )
