"""`dwelly check`: the smoke check of a deployment, the first command at the hook-up.

Talks to `BASE_URL` with `API_KEY` (the mock or the live server) and prints one line per check:
`GET /messages`, `GET /contacts`, `GET /v1/models` (the configured models are offered), one cheap
chat call (`TRIAGE_MODEL`, structured output as triage uses it), the webhook subscription and the
webhook route. Exit code 1 when any check failed. It never registers a webhook itself: a new
registration rotates the secret, and a running agent would then refuse every signed event.
The webhook URL is `WEBHOOK_URL`, as for the agent; without it both webhook checks are skipped.
Run it where the URL resolves: on the host for a tunnel URL, inside the compose network
(`docker compose exec agent dwelly check`) for the rehearsal's `http://agent:8091/...`.
"""

import argparse
import asyncio
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

import aiohttp
import openai
from pydantic import BaseModel

from dwelly.core.config import ApiSettings
from dwelly.mail.api import ApiError, MailboxApi
from dwelly.mail.wire import Subscription
from dwelly.model.client import ModelClient, ModelError

logger = logging.getLogger(__name__)

Status = Literal["PASS", "FAIL", "SKIP"]
AGENT_REGISTERS = (
    "the agent registers it at start; look for 'webhook: ping delivered' in its log"
)


@dataclass(frozen=True)
class CheckResult:
    """The outcome of one check, printed as one line."""

    name: str
    status: Status
    detail: str

    def line(self) -> str:
        return f"{self.status}  {self.name}: {self.detail}"


class Pong(BaseModel):
    """The chat check's structured answer."""

    ok: bool


def exit_code(results: Sequence[CheckResult]) -> int:
    """1 when any check failed; a skip is not a failure."""
    return 1 if any(r.status == "FAIL" for r in results) else 0


def models_result(available: Sequence[str], wanted: dict[str, str]) -> CheckResult:
    """Every configured model (by its variable) must be one the key accepts."""
    missing = [
        f"{name}={model}" for name, model in wanted.items() if model not in available
    ]
    if missing:
        return CheckResult("models", "FAIL", f"not offered: {', '.join(missing)}")
    return CheckResult(
        "models",
        "PASS",
        f"{len(available)} models offered, the configured ones included",
    )


def subscription_result(
    webhook_url: str | None, current: Subscription | None
) -> CheckResult:
    """Is the server's webhook registration the URL this agent serves? Never shows the secret."""
    registered = current.url if current else "none"
    if webhook_url is None:
        return CheckResult(
            "subscription",
            "SKIP",
            f"no WEBHOOK_URL; current subscription: {registered}",
        )
    if current is not None and current.url == webhook_url:
        return CheckResult("subscription", "PASS", f"registered for {webhook_url}")
    return CheckResult(
        "subscription",
        "FAIL",
        f"registered for {registered}, not {webhook_url} ({AGENT_REGISTERS})",
    )


def route_result(
    webhook_url: str | None, status: int | None, error: str | None
) -> CheckResult:
    """An unsigned event must be refused with 401: the route is reachable and checks signatures."""
    name = "webhook route"
    if webhook_url is None:
        return CheckResult(name, "SKIP", "no WEBHOOK_URL")
    if error is not None:
        return CheckResult(name, "FAIL", f"{webhook_url} unreachable: {error}")
    if status == 401:
        return CheckResult(
            name, "PASS", f"{webhook_url} refuses an unsigned event (401)"
        )
    if status == 503:
        return CheckResult(
            name,
            "FAIL",
            f"{webhook_url} answers 503: the agent's registration is not finished",
        )
    return CheckResult(
        name,
        "FAIL",
        f"{webhook_url} answers {status} to an unsigned event, expected 401 "
        "(a tunnel error page is 5xx; 200 means no signature check)",
    )


class SmokeCheck:
    """Runs every check once against the configured server; used by `main` and the smoke test.

    Every failure becomes a FAIL line; `run` itself does not raise for server or network errors.
    """

    def __init__(self, settings: ApiSettings, timeout_s: float = 30) -> None:
        self.settings = settings
        self.timeout_s = timeout_s

    async def run(self) -> list[CheckResult]:
        settings = self.settings
        key = settings.api_key.get_secret_value()
        async with MailboxApi(settings.base_url, key, timeout_s=self.timeout_s) as api:
            results = [await self.messages(api), await self.contacts(api)]
            model = ModelClient(
                settings.base_url, key, settings.triage_model, self.timeout_s * 2
            )
            try:
                results += [await self.models(model), await self.chat(model)]
            finally:
                await model.aclose()
            webhook_url = settings.webhook_url
            results.append(await self.subscription(api, webhook_url))
        results.append(await self.route(webhook_url))
        return results

    async def messages(self, api: MailboxApi) -> CheckResult:
        try:
            page = await api.list_page()
        except ApiError as error:
            return CheckResult("messages", "FAIL", str(error))
        return CheckResult(
            "messages", "PASS", f"{len(page.messages)} message(s) on the first page"
        )

    async def contacts(self, api: MailboxApi) -> CheckResult:
        try:
            landlords = await api.contacts(role="landlord")
            contractors = await api.contacts(role="contractor")
        except ApiError as error:
            return CheckResult("contacts", "FAIL", str(error))
        return CheckResult(
            "contacts",
            "PASS",
            f"{len(landlords)} landlord(s), {len(contractors)} contractor(s)",
        )

    async def models(self, model: ModelClient) -> CheckResult:
        try:
            available = await model.list_models()
        except openai.OpenAIError as error:
            return CheckResult(
                "models", "FAIL", f"GET /v1/models failed: {describe(error)}"
            )
        return models_result(available, self.settings.models())

    async def chat(self, model: ModelClient) -> CheckResult:
        messages = [
            {"role": "system", "content": "Answer with ok set to true."},
            {"role": "user", "content": "ping"},
        ]
        try:
            pong, record = await model.json("smoke_check", Pong, messages)
        except (ModelError, openai.OpenAIError) as error:
            return CheckResult("chat", "FAIL", f"{model.model}: {describe(error)}")
        detail = (
            f"{model.model} answered ok={pong.ok} in {record.latency_ms} ms, "
            f"{record.prompt_tokens}/{record.completion_tokens} tokens, "
            f"call id {record.call_id or '-'}"
        )
        return CheckResult("chat", "PASS" if pong.ok else "FAIL", detail)

    async def subscription(
        self, api: MailboxApi, webhook_url: str | None
    ) -> CheckResult:
        try:
            current = await api.current_subscription()
        except ApiError as error:
            return CheckResult("subscription", "FAIL", str(error))
        return subscription_result(webhook_url, current)

    async def route(self, webhook_url: str | None) -> CheckResult:
        """POST an unsigned `message.received` to the webhook URL (it wakes nothing: refused)."""
        if webhook_url is None:
            return route_result(None, None, None)
        body = {
            "id": "evt_dwelly_check",
            "type": "message.received",
            "created_at": "2026-01-01T00:00:00.000Z",
            "data": {},
        }
        timeout = aiohttp.ClientTimeout(total=10)
        try:
            async with (
                aiohttp.ClientSession(timeout=timeout) as session,
                session.post(webhook_url, data=json.dumps(body)) as response,
            ):
                return route_result(webhook_url, response.status, None)
        except (aiohttp.ClientError, TimeoutError) as error:
            return route_result(webhook_url, None, type(error).__name__)


def describe(error: Exception) -> str:
    """An error as one short line: the class and, for API errors, the status (never a key)."""
    status = getattr(error, "status_code", None)
    text = f"{type(error).__name__}"
    return f"{text} (status {status})" if status is not None else text


def parse_command(argv: Sequence[str]) -> str | None:
    """The `dwelly` command line: no argument runs the agent, `check` the smoke check."""
    parser = argparse.ArgumentParser(
        prog="dwelly", description="The mailbox agent; `dwelly check` checks a server."
    )
    parser.add_argument("command", nargs="?", choices=["check"])
    return parser.parse_args(list(argv)).command


def run_check() -> int:
    """`dwelly check`: run the checks, print one line each, return the exit code."""
    logging.basicConfig(level=logging.ERROR, format="%(levelname)s %(message)s")
    settings = ApiSettings.load()
    print(f"dwelly check against {settings.base_url}")
    results = asyncio.run(SmokeCheck(settings).run())
    for result in results:
        print(result.line())
    return exit_code(results)
