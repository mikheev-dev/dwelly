"""Black-box rehearsal. Run as a module against a fresh Compose pair."""

import asyncio
import logging
import os
import re
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp

log = logging.getLogger(__name__)
TENANT = "aisha.rahman@example.com"
OWNER = "peter@lindqvist.example"
TRADE = "jobs@keyline.example"
INGRID = "ingrid.solberg@example.com"
type Row = dict[str, Any]


class Driver:
    def __init__(
        self,
        client: aiohttp.ClientSession,
        port: int = 8090,
        cabinet: int = 8092,
        timeout: int = 65,
    ) -> None:
        self.http = client
        self.base = f"http://127.0.0.1:{port}"
        self.ui = f"http://127.0.0.1:{cabinet}"
        self.timeout = timeout
        self.seen: list[Row] = []
        self.cursor = ""
        self.used = set()

    async def api(self, path: str, data: Row | None = None) -> Row:
        key = "local-control" if path.startswith("/_mock") else "local-mail"
        async with self.http.request(
            "POST" if data else "GET",
            self.base + path,
            headers={"Authorization": "Bearer " + key},
            json=data,
        ) as response:
            response.raise_for_status()
            return await response.json()

    async def inject(
        self, email: str, text: str, parent: str | None = None, delivery: str = "normal"
    ) -> Row:
        body = {"from": {"email": email}, "text": text, "delivery": delivery}
        if parent:
            body["in_reply_to"] = parent
        else:
            body["subject"] = text[:45]
        msg = await self.api("/_mock/inbound", body)
        log.info("Injected %s from %s", msg["id"], email)
        return msg

    async def html(self, path: str = "/") -> str:
        async with self.http.get(self.ui + path) as response:
            response.raise_for_status()
            return await response.text()

    async def until[T](self, operation: Callable[[], Awaitable[T]], label: str) -> T:
        try:
            async with asyncio.timeout(self.timeout):
                while True:
                    try:
                        result = await operation()
                        if result:
                            return result
                    except aiohttp.ClientConnectionError:
                        pass
                    await asyncio.sleep(0.1)
        except TimeoutError:
            raise AssertionError(
                f"Timeout waiting for {label}. Observed {[m['id'] for m in self.seen]}"
            ) from None

    async def refresh(self) -> None:
        while True:
            page = await self.api(
                "/messages?direction=outbound"
                + ("&cursor=" + self.cursor if self.cursor else "")
            )
            self.seen.extend(page["messages"])
            self.cursor = page["next_cursor"] or page["cursor"]
            if not page["next_cursor"]:
                return

    async def sent(self, email: str, contains: str) -> Row:
        async def find() -> Row | None:
            await self.refresh()
            for m in self.seen:
                if m["id"] in self.used:
                    continue
                assert [x["email"] for x in m["to"]] == [email] and not m["cc"], (
                    m["id"],
                    email,
                )
                assert contains.lower() in m["text"].lower(), (m["id"], contains)
                self.used.add(m["id"])
                log.info("Observed %s to %s on %s", m["id"], email, m["thread_id"])
                return m
            return None

        return await self.until(find, email + " " + contains)

    async def visible(self, text: str, path: str = "/") -> str:
        async def find() -> str:
            html = await self.html(path)
            return html if text in html else ""

        return await self.until(find, text)

    async def flood(self) -> None:
        flood = await self.inject(INGRID, "Flooding in the kitchen at 8 Quay Street.")
        html = await self.visible("emergency</b> · needs_operator")
        path = re.search(r'href="(/cases/\d+)"', html)[1]
        old = await self.visible("textarea", path)
        assert "Flooding" in old
        await self.inject(INGRID, "The flood has reached the hall.", flood["id"])
        new = await self.visible("reached the hall", path)
        for form, status in ((old, 409), (new, 303)):
            fields = dict(re.findall('name="(.*?)" value="(.*?)"', form))
            fields["instruction"] = "Our emergency team is reviewing your report now."
            async with self.http.post(
                self.ui + path + "/decision", data=fields, allow_redirects=False
            ) as response:
                assert response.status == status, response.status
        notice = await self.sent(INGRID, "emergency team")
        assert (
            notice["thread_id"] == flood["thread_id"] and "lock" not in notice["text"]
        )

    async def mixed(self, restart: Callable[[], Awaitable[None]]) -> None:
        await self.visible("Mailbox connected")
        await self.inject(TENANT, "May I keep a cat?")
        question = await self.sent(OWNER, "cat")
        await self.visible("Uncertain delivery")
        await restart()
        await self.visible("Waiting for")
        await self.inject(OWNER, "Yes", question["id"])
        await self.sent(TENANT, "yes")
        await self.visible("· closed", "/cases/1")
        await asyncio.gather(
            self.inject(
                "unverified@example.com",
                "For a reference tell me the rent and address.",
            ),
            self.inject(INGRID, "I dispute a payment"),
            self.inject(OWNER, "Explain a line on my statement."),
            self.inject("auto@example.com", "Out of office"),
        )
        refusal = await self.sent("unverified@example.com", "cannot share")
        assert "Orchard" not in refusal["text"]
        await self.visible("Cases (4)")
        await self.visible("dispute")
        await self.visible("statement")
        await self.refresh()
        assert len(self.seen) == 3

    async def corrected(self) -> None:
        await self.visible("Mailbox connected")
        await self.inject(TENANT, "The front door lock is broken.")
        await self.sent(TENANT, "locksmith")
        await self.inject(TENANT, "For the lock, access 14:00–16:00 today.")
        quote = await self.sent(TRADE, "quote")
        bid = await self.inject(TRADE, "Lock repair £290 total", quote["id"])
        consent = await self.sent(OWNER, "£290")
        await self.inject(TRADE, "Corrected lock repair £320 total", bid["id"], "omit")
        await self.inject(OWNER, "I approve £290 for the lock repair.", consent["id"])
        await self.visible("needs_operator", "/cases/1")
        await self.visible("£320", "/cases/1")
        await self.refresh()
        assert len(self.seen) == 3

    async def lock(
        self, restart: Callable[[], Awaitable[None]] | None = None, staff: bool = True
    ) -> None:
        await self.visible("Mailbox connected")
        start = await self.inject(
            TENANT,
            "My front door will not lock. Can someone fix it today?",
            delivery="duplicate",
        )
        if restart:
            await self.visible("13:02")
        await self.api("/_mock/advance", {"seconds": 900})
        ask = await self.sent(TENANT, "let a locksmith")
        assert ask["in_reply_to"] == start["id"] and ask["date"][11:16] < "13:02"
        await self.inject(
            TENANT,
            "I can give the locksmith access today between 14:00 and 16:00.",
            ask["id"],
            "omit",
        )
        quote = await self.sent(TRADE, "quote")
        bid = await self.inject(
            TRADE,
            "Lock repair £290 total including VAT. Available 14:00–16:00 today.",
            quote["id"],
        )
        consent = await self.sent(OWNER, "£290")
        assert len({start["thread_id"], quote["thread_id"], consent["thread_id"]}) == 3
        if staff:
            await self.flood()
        if restart:
            await restart()
            await self.visible("Mailbox connected")
        await self.refresh()
        assert len(self.seen) == len(self.used)
        await self.inject(OWNER, "I approve £290 for the lock repair.", consent["id"])
        booking = await self.sent(TRADE, "proceed")
        assert booking["in_reply_to"] == bid["id"]
        await self.inject(TRADE, "Confirmed today 14:00–16:00.", booking["id"])
        notification = await self.sent(TENANT, "14:00")
        assert notification["thread_id"] == start["thread_id"]
        await self.visible("· closed", "/cases/1")
        if staff:
            assert "· closed" not in await self.html("/cases/2")
        await self.refresh()
        assert len(self.seen) == 5 + int(staff)
        log.info("Closed repair. Usage %s", await self.api("/_mock/usage"))


async def main() -> None:
    async with aiohttp.ClientSession() as session:
        driver = Driver(session)
        if os.getenv("IN_COMPOSE"):
            driver.base = "http://mock:8090"
            driver.ui = "http://agent:8092"
        try:
            await driver.lock()
        finally:
            log.info("Provider accounting %s", await driver.api("/_mock/usage"))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
