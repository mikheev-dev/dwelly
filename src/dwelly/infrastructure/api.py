import logging
import secrets
import time
from typing import Any

import aiohttp

from dwelly.domain.models import Record
from dwelly.infrastructure.schemas import Message
from dwelly.infrastructure.store import Store

log = logging.getLogger(__name__)


class API:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        base: str,
        key: str,
        store: Store,
        triage: str,
        case: str,
    ) -> None:
        self.session = session
        self.base = base.rstrip("/")
        self.headers = {"Authorization": "Bearer " + key}
        self.models = {"case": case, "triage": triage}
        self.store = store

    async def request(self, method: str, path: str, **kwargs: Any) -> Record:
        try:
            async with self.session.request(
                method,
                self.base + path,
                headers=self.headers,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(
                    total=60 if path.endswith("completions") else 10
                ),
                **kwargs,
            ) as r:
                if path == "/v1/models" and r.status in (404, 405):
                    log.warning("Model discovery unavailable")
                    return {}
                if r.status >= 300:
                    log.warning("%s %s status=%s", method, path, r.status)
                    raise RuntimeError(f"{path} HTTP {r.status}")
                data = await r.json()
                if not isinstance(data, dict):
                    raise TypeError("Invalid response")
                if path.endswith("completions"):
                    data["call_id"] = r.headers.get("X-Sim-Call-Id")
                return data
        except aiohttp.ClientError, TimeoutError, ValueError:
            raise RuntimeError(f"{path} transport failure") from None

    async def verify(self) -> None:
        previous = self.store.mail()
        if previous:
            page = await self.page("")
            if (
                not page["messages"]
                or Message.model_validate(page["messages"][0]) != previous[0]
            ):
                raise RuntimeError(
                    "Mailbox changed. Choose a fresh DWELLY_DB before resuming."
                )
        result = await self.request("GET", "/v1/models")
        if result:
            allowed = {
                m["id"] if isinstance(m, dict) else m
                for m in result.get("data", result.get("models", []))
            }
            if not set(self.models.values()) <= allowed:
                raise RuntimeError("Configured model unavailable")

    async def page(self, cursor: str) -> Record:
        return await self.request(
            "GET", "/messages", params={"cursor": cursor} if cursor else {}
        )

    async def contacts(self, **params: str) -> list[Record]:
        return (await self.request("GET", "/contacts", params=params))["contacts"]

    async def send(self, payload: Record) -> Message:
        return Message.model_validate(
            await self.request("POST", "/messages", json=payload)
        )

    async def chat(self, stage: str, payload: Record, case_id: int) -> Record:
        start = time.monotonic()
        model = self.models[stage]
        record = {"model": model, "stage": stage, "prompt": "v1", "status": "failed"}
        call = secrets.token_hex(10)
        try:
            data = await self.request(
                "POST",
                "/v1/chat/completions",
                json={**payload, "model": model, "stream": False},
            )
            call = data.get("call_id") or call
            reply = data["choices"][0]["message"]
            record.update(
                model=data.get("model", model),
                usage=data.get("usage"),
                status="ok",
                tools=[t["function"]["name"] for t in reply.get("tool_calls") or []],
            )
            return reply
        finally:
            record["ms"] = round((time.monotonic() - start) * 1000)
            self.store.log_call(case_id, call, record)
            log.info("Model %s %s %s", call, stage, record["status"])
