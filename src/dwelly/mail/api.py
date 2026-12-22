"""Thin client for the mailbox HTTP API (`openapi.json`); the only module that talks to it.

Every message it reads or sends moves `seen_sim_time`, the sim clock of the log lines.
"""

import json
import logging
import time
import urllib.parse
from types import TracebackType
from typing import Any, Self

import aiohttp
from pydantic import BaseModel, ValidationError

from dwelly.core.log import seen_sim_time
from dwelly.mail.wire import (
    Contact,
    ContactList,
    CurrentSubscription,
    Direction,
    ErrorResponse,
    Message,
    MessageList,
    Role,
    SendMessage,
    Subscribed,
    Subscription,
    parse_time,
)

logger = logging.getLogger(__name__)

BODY_LIMIT = 2000
# A request slower than this is logged as a warning; others only at DEBUG.
SLOW_MS = 2000


def note_sim_time(message: Message) -> None:
    """Move the log lines' sim clock to `message.date`; a malformed date is only ignored (logging must not fail a call)."""
    try:
        seen_sim_time.advance(parse_time(message.date))
    except ValueError:
        logger.debug("message %s has a malformed date", message.id)


class ApiError(Exception):
    """A failed API call. `status` is None for transport errors; `code` is the spec's
    error code, or `transport` / `bad_response`. The API key is never part of it."""

    def __init__(
        self,
        operation: str,
        status: int | None,
        code: str,
        message: str,
        body: str = "",
    ) -> None:
        super().__init__(operation, status, code, message)
        self.operation = operation
        self.status = status
        self.code = code
        self.message = message
        self.body = body[:BODY_LIMIT]

    def __str__(self) -> str:
        return f"{self.operation} failed: status={self.status} code={self.code}: {self.message}"


class MailboxApi:
    """Async client for the mailbox API; use as `async with MailboxApi(url, key) as api`.

    Every failure surfaces as `ApiError`. Used by `MailPoller` (and later the case agent's tools).
    Pass `session` to share one; otherwise the client opens and closes its own.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        session: aiohttp.ClientSession | None = None,
        timeout_s: float = 15,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.session = session
        self.owns_session = session is None
        self.timeout = aiohttp.ClientTimeout(total=timeout_s)

    async def __aenter__(self) -> Self:
        if self.session is None:
            self.session = aiohttp.ClientSession()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self.owns_session and self.session is not None:
            await self.session.close()
            self.session = None

    async def list_page(
        self,
        cursor: str | None = None,
        since: str | None = None,
        direction: Direction | None = None,
        limit: int | None = None,
    ) -> MessageList:
        """One page of `GET /messages`; `None` filters are left out of the query."""
        params = {
            "cursor": cursor,
            "since": since,
            "direction": direction,
            "limit": limit,
        }
        status, data = await self.request("GET", "/messages", params=params)
        page = self.parse("GET /messages", MessageList, data, status)
        for message in page.messages:
            note_sim_time(message)
        return page

    async def list_messages(
        self, cursor: str | None = None
    ) -> tuple[list[Message], str]:
        """Follow `next_cursor` to the end; return all messages and the cursor for the next poll."""
        messages: list[Message] = []
        while True:
            page = await self.list_page(cursor=cursor)
            messages.extend(page.messages)
            if page.next_cursor is None:
                return messages, page.cursor
            if page.next_cursor == cursor:
                logger.warning("api GET /messages -> cursor did not advance")
                raise ApiError(
                    "GET /messages",
                    200,
                    "bad_response",
                    "next_cursor did not advance.",
                )
            cursor = page.next_cursor

    async def get_message(self, message_id: str) -> Message:
        """`GET /messages/{id}`; raises `ApiError` with status 404 for an unknown id."""
        operation = "GET /messages/{id}"
        path = f"/messages/{urllib.parse.quote(message_id, safe='')}"
        status, data = await self.request("GET", path, operation)
        return self.parse(operation, Message, data, status)

    async def send(self, req: SendMessage) -> Message:
        """`POST /messages`: sends real mail, not idempotent; a retry may send a second copy."""
        body = req.model_dump(by_alias=True, exclude_none=True, mode="json")
        status, data = await self.request("POST", "/messages", json_body=body)
        message = self.parse("POST /messages", Message, data, status)
        note_sim_time(message)
        return message

    async def contacts(
        self, email: str | None = None, role: Role | None = None
    ) -> list[Contact]:
        """`GET /contacts`; the API requires at least one of `email` and `role`."""
        status, data = await self.request(
            "GET", "/contacts", params={"email": email, "role": role}
        )
        return self.parse("GET /contacts", ContactList, data, status).contacts

    async def subscribe(self, url: str) -> Subscribed:
        """`POST /subscriptions`: replaces any earlier URL and issues a new secret; pings `url`."""
        status, data = await self.request(
            "POST", "/subscriptions", json_body={"url": url}
        )
        return self.parse("POST /subscriptions", Subscribed, data, status)

    async def current_subscription(self) -> Subscription | None:
        """`GET /subscriptions`: the registered webhook, or None."""
        status, data = await self.request("GET", "/subscriptions")
        parsed = self.parse("GET /subscriptions", CurrentSubscription, data, status)
        return parsed.subscription

    def parse[T: BaseModel](
        self, operation: str, model: type[T], data: Any, status: int
    ) -> T:
        """Validate a decoded body as `model`; a mismatch is an `ApiError` (`bad_response`)."""
        try:
            return model.model_validate(data)
        except ValidationError:
            logger.warning("api %s -> bad_response", operation)
            raise ApiError(
                operation,
                status,
                "bad_response",
                f"Response does not match {model.__name__}.",
                json.dumps(data)[:BODY_LIMIT],
            ) from None

    async def request(
        self,
        method: str,
        path: str,
        operation: str | None = None,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> tuple[int, Any]:
        """Send one request; return the status and decoded JSON body or raise `ApiError`.

        `operation` is the path template for errors; logs show the real `path`."""
        label = f"{method} {path}"
        operation = operation or label
        if self.session is None:
            raise RuntimeError("MailboxApi must be used as an async context manager")
        query = {k: v for k, v in (params or {}).items() if v is not None}
        started = time.perf_counter()
        try:
            async with self.session.request(
                method,
                self.base_url + path,
                params=query,
                json=json_body,
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=self.timeout,
            ) as response:
                status = response.status
                text = (await response.read()).decode("utf-8", errors="replace")
        except (aiohttp.ClientError, TimeoutError) as error:
            logger.warning("api %s -> transport error: %s", label, type(error).__name__)
            raise ApiError(
                operation, None, "transport", type(error).__name__
            ) from error
        elapsed_ms = (time.perf_counter() - started) * 1000
        level = logging.WARNING if elapsed_ms > SLOW_MS else logging.DEBUG
        logger.log(level, "api %s -> %d in %.0fms", label, status, elapsed_ms)
        return status, self.decode(operation, status, text)

    def decode(self, operation: str, status: int, text: str) -> Any:
        """Parse a body as JSON; for status 400 and up raise `ApiError` from the spec's error body."""
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            logger.warning("api %s -> %d bad_response", operation, status)
            raise ApiError(
                operation, status, "bad_response", "Body is not valid JSON.", text
            ) from None
        if status < 400:
            return data
        try:
            detail = ErrorResponse.model_validate(data).error
        except ValidationError:
            logger.warning("api %s -> %d bad_response", operation, status)
            raise ApiError(
                operation, status, "bad_response", "Unrecognised error body.", text
            ) from None
        logger.warning("api %s -> %d %s", operation, status, detail.code)
        raise ApiError(operation, status, detail.code, detail.message, text)
