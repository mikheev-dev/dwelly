import asyncio
import logging
from collections.abc import Awaitable, Callable
from functools import partial

from .agent import CaseAgent
from .mailbox import Reader
from .models import Case
from .policy import Blocked
from .tools import WRITES, Action

log = logging.getLogger(__name__)


def stop(case: Case, action: Action) -> None:
    case.ready = False
    case.reason = action.reason
    last = case.history[-1]
    if last.action == "staff_reply" and action.name == "wait_for":
        case.reason = f"Acknowledgement sent ({last.id}). Waiting for staff follow-up."
        return
    if action.name == "hand_over":
        case.pause(action.reason)
    elif action.name == "wait_for" and last.action in {
        "ask_access",
        "request_quote",
        "request_approval",
        "authorize",
        "ask_owner",
    }:
        case.reason = f"Waiting for {last.email} ({last.id}) · {action.reason}"
    elif (
        action.name == "resolve"
        and last.action in {"notify", "refuse"}
        and not case.deadline
    ):
        case.status = "closed"
    else:
        case.pause("Unsupported stop. Check outstanding work and evidence.")


class Dispatcher:
    def __init__(
        self, reader: Reader, deliver: Callable[[Case, Action], Awaitable[None]]
    ) -> None:
        self.reader = reader
        self.store = reader.store
        self.agent = CaseAgent(reader.api)
        self.deliver = deliver
        self.running: dict[int, asyncio.Task[None]] = {}
        self.changed = reader.changed

    async def work(self, c: Case) -> None:
        try:
            if c.turns >= 6:
                raise ValueError("Continuation limit")
            action = await self.agent.run(
                c, lambda: self.store.get(c.id).revision == c.revision
            )
            if self.store.get(c.id).revision != c.revision:
                return
            with self.store.db:
                self.store.event(
                    c.id, action.name, action.source + " · " + action.reason
                )
            if action.name in WRITES:
                await self.deliver(c, action)
            else:
                stop(c, action)
                with self.store.db:
                    self.store.save(c)
        except (
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            RuntimeError,
            TimeoutError,
        ) as exc:
            log.warning("Case %s stopped (%s)", c.id, type(exc).__name__)
            if self.store.get(c.id).revision == c.revision:
                c.pause(
                    str(exc)
                    if isinstance(exc, Blocked)
                    else f"Action blocked ({type(exc).__name__}). Check evidence before retry."
                )
                with self.store.db:
                    self.store.save(c)

    def finished(self, c: Case, task: asyncio.Task[None]) -> None:
        self.running.pop(c.id, None)
        if not task.cancelled() and (exc := task.exception()):
            log.error("Case %s failed with %s", c.id, type(exc).__name__)
            if self.store.get(c.id).revision == c.revision:
                c.pause("Internal error. Check service logs before retrying.")
                with self.store.db:
                    self.store.save(c)
        self.changed.set()

    def schedule(self) -> None:
        blocked = {r["case_id"] for r in self.store.uncertain()}
        for c in self.store.cases():
            if len(self.running) >= 4:
                return
            if (
                c.id in self.running
                or c.id in blocked
                or not c.ready
                or c.status != "open"
            ):
                continue
            if (
                c.urgency == "routine"
                and sum(
                    self.store.get(cid).urgency == "routine" for cid in self.running
                )
                >= 3
            ):
                continue
            task = asyncio.create_task(self.work(c))
            self.running[c.id] = task
            task.add_done_callback(partial(self.finished, c))

    async def run(self) -> None:
        try:
            while True:
                self.changed.clear()
                self.schedule()
                await self.changed.wait()
        finally:
            tasks = list(self.running.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
