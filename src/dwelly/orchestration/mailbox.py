import asyncio
from typing import Protocol

from dwelly.agent.agent import Gateway
from dwelly.domain.models import Record
from dwelly.infrastructure.schemas import Message
from dwelly.infrastructure.store import Store
from dwelly.orchestration.triage import TriageService


class MailAPI(Gateway, Protocol):
    async def page(self, cursor: str) -> Record: ...
    async def send(self, payload: Record) -> Message: ...


class Reader:
    def __init__(self, store: Store, api: MailAPI) -> None:
        self.store = store
        self.api = api
        self.triage = TriageService(store, api)
        self.lock = asyncio.Lock()
        self.slots = asyncio.Semaphore(4)
        self.health = "starting"
        self.callback = False
        self.changed = asyncio.Event()
        self.pending: dict[str, asyncio.Task[None]] = {}

    async def classify(self, m: Message) -> None:
        try:
            async with self.slots:
                await self.triage.route(m)
        finally:
            self.pending.pop(m.id, None)
            self.changed.set()

    async def sync(self, wait: bool = True) -> None:
        async with self.lock:
            self.health = "syncing"
            while True:
                previous = self.store.meta("cursor")
                page = await self.api.page(previous)
                cursor = page["next_cursor"] or page["cursor"]
                if (
                    not isinstance(cursor, str)
                    or not cursor
                    or page["next_cursor"]
                    and cursor == previous
                ):
                    raise ValueError("Invalid cursor")
                self.store.ingest(
                    [Message.model_validate(m) for m in page["messages"]], cursor
                )
                if not page["next_cursor"]:
                    break
            for m in self.store.mail(pending=True):
                if m.id not in self.pending:
                    self.pending[m.id] = asyncio.create_task(self.classify(m))
            tasks = list(self.pending.values())
            self.health = "connected"
        if wait and tasks:
            await asyncio.gather(*(asyncio.shield(t) for t in tasks))
