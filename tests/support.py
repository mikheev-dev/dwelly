"""Helpers shared by test folders (importable as `tests.support`; conftest files are not).

Mainly a temporary Postgres schema per test, used by `tests/db` and `tests/e2e`.
"""

import asyncio
import os
import secrets
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import asyncpg
import pytest
from openai.types.chat import ParsedChatCompletionMessage, ParsedFunctionToolCall
from openai.types.chat.parsed_function_tool_call import ParsedFunction
from pydantic import BaseModel

from dwelly.agent.tools import TOOLS
from dwelly.mail.wire import Address, Message, MessageHeaders, format_time
from dwelly.model.client import CallRecord, Messages
from dwelly.model.fakes import FakeCall, FakeModelClient
from dwelly.policy import Confidence, Topic, Urgency
from dwelly.store.store import Store
from dwelly.triage.models import Issue, TriageOutput

DEFAULT_URL = "postgresql://dwelly:dwelly@127.0.0.1:5432/dwelly"
NOT_RUNNING = "Postgres is not running: docker compose up -d db"


@dataclass(frozen=True)
class DbSchema:
    """A temporary schema in the test database; `store()` opens a `Store` on it."""

    url: str
    schema: str

    @asynccontextmanager
    async def store(self) -> AsyncIterator[Store]:
        store = await Store.open(self.url, schema=self.schema)
        try:
            yield store
        finally:
            await store.close()


def database_url() -> str:
    """The test database: `DWELLY_TEST_DATABASE_URL`, else the compose `db` service on localhost."""
    return os.environ.get("DWELLY_TEST_DATABASE_URL", DEFAULT_URL)


async def run_ddl(url: str, statement: str) -> None:
    """Run one statement on a short-lived connection."""
    connection = await asyncpg.connect(url, timeout=5)
    try:
        await connection.execute(statement)
    finally:
        await connection.close()


def create_schema() -> tuple[str, str]:
    """Create `test_<random>`; one-line failure when Postgres is down. Returns (url, schema)."""
    url = database_url()
    schema = f"test_{secrets.token_hex(6)}"
    try:
        asyncio.run(run_ddl(url, f"CREATE SCHEMA {schema}"))
    except OSError, TimeoutError, asyncpg.CannotConnectNowError:
        pytest.fail(NOT_RUNNING, pytrace=False)
    return url, schema


def drop_schema(url: str, schema: str) -> None:
    """Drop the schema and everything in it."""
    asyncio.run(run_ddl(url, f"DROP SCHEMA IF EXISTS {schema} CASCADE"))


def schema_lifecycle() -> Iterator[DbSchema]:
    """Generator for the `db` fixture: create a schema, yield it, drop it afterwards."""
    url, schema = create_schema()
    try:
        yield DbSchema(url, schema)
    finally:
        drop_schema(url, schema)


# --- builders and fakes shared by the triage tests ---------------------------------------------

T0 = datetime(2026, 4, 13, 9, 2, tzinfo=UTC)


def build_message(
    message_id: str,
    sender: str = "aisha.rahman@example.com",
    subject: str = "Help",
    text: str = "Hello",
    date: datetime = T0,
    thread_id: str | None = None,
    direction: str = "inbound",
    to: str = "office@northgatelets.example",
) -> Message:
    """A wire `Message`; an outbound one goes from the agency (`to` is then the recipient)."""
    agency = Address(email="office@northgatelets.example")
    person = Address(email=sender if direction == "inbound" else to)
    return Message(
        id=message_id,
        thread_id=thread_id or f"thr_{message_id}",
        direction=direction,
        from_=person if direction == "inbound" else agency,
        to=[agency if direction == "inbound" else person],
        cc=[],
        subject=subject,
        text=text,
        date=format_time(date),
        in_reply_to=None,
        headers=MessageHeaders(
            message_id=f"<{message_id}@x>", in_reply_to=None, references=[]
        ),
    )


def build_issue(**changes: Any) -> Issue:
    """A routine, high-confidence maintenance issue; override fields by keyword."""
    fields: dict[str, Any] = {
        "case_id": None,
        "confidence": Confidence.HIGH,
        "title": "Something",
        "urgency": Urgency.ROUTINE,
        "topic": Topic.MAINTENANCE,
        "summary": "A summary",
        "reason": "Because",
    }
    return Issue(**(fields | changes))


class RuleModel(FakeModelClient):
    """A fake model for tests that triage several emails at once.

    Answers by the email's subject (the prompt has a `Subject: ...` line), so the order of
    calls does not matter. Unknown subjects get `default`. `answers` can be changed mid-test.
    """

    def __init__(
        self,
        answers: dict[str, TriageOutput] | None = None,
        default: Issue | None = None,
    ) -> None:
        super().__init__({})
        self.answers = answers or {}
        self.default = default or build_issue()
        self.failing: dict[
            str, Exception
        ] = {}  # subject -> error raised for that email

    async def json[T: BaseModel](
        self, purpose: str, output: type[T], messages: Messages
    ) -> tuple[T, CallRecord]:
        self.calls.append(FakeCall(purpose, messages, output=output))
        prompt = messages[-1]["content"]
        for subject, error in self.failing.items():
            if f"Subject: {subject}\n" in prompt:
                raise error
        for subject, answer in self.answers.items():
            if f"Subject: {subject}\n" in prompt:
                return answer, self.record(purpose, messages)  # type: ignore[return-value]
        fallback = TriageOutput(auto_reply=False, issues=[self.default])
        return fallback, self.record(purpose, messages)  # type: ignore[return-value]


def tool_message(*calls: BaseModel) -> ParsedChatCompletionMessage[Any]:
    """An assistant message that calls tools, as `ModelClient.tools` returns it (arguments parsed).

    Each call is a tool arguments model of `dwelly.agent.tools`; the tool name comes from `TOOLS`.
    """
    names = {model: name for name, model, _ in TOOLS}
    return ParsedChatCompletionMessage[Any](
        role="assistant",
        content=None,
        tool_calls=[
            ParsedFunctionToolCall(
                id=f"call_{number}",
                type="function",
                function=ParsedFunction(
                    name=names[type(args)],
                    arguments=args.model_dump_json(),
                    parsed_arguments=args,
                ),
            )
            for number, args in enumerate(calls, start=1)
        ],
    )
