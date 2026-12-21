import logging
import secrets

from dwelly.agent.schemas import Action
from dwelly.agent.tools import WRITES
from dwelly.diagnostics import failure_location
from dwelly.domain.models import Case, Entry, Record
from dwelly.domain.policy import render
from dwelly.infrastructure.schemas import Message
from dwelly.orchestration.mailbox import Reader

log = logging.getLogger(__name__)


class Delivery:
    def __init__(self, reader: Reader) -> None:
        self.reader = reader
        self.store = reader.store

    async def send(self, c: Case, a: Action) -> None:
        role = WRITES[a.name].role
        contacts = await self.reader.api.contacts(role=role) if role else []
        payload = render(c, a.name, contacts)
        await self.reader.sync()
        if self.store.get(c.id).revision != c.revision:
            return
        if self.store.mail(True) or c.status != "open":
            raise ValueError("Unreviewed mail")
        ref = secrets.token_hex(6)
        payload["text"] += f"\n\nAgency ref {ref}"
        with self.store.db:
            self.store.record_attempt(ref, c.id, a.name, payload)
        try:
            receipt = await self.reader.api.send(payload)
            if not matches(receipt, payload):
                raise ValueError("Mismatched receipt")
            self.confirm(ref, c.id, a.name, receipt)
        except (RuntimeError, TimeoutError, ValueError, KeyError, TypeError) as exc:
            log.warning("Case %s delivery uncertain (%s)", c.id, failure_location(exc))
            self.uncertain(c.id)

    def uncertain(self, cid: int) -> None:
        with self.store.db:
            c = self.store.get(cid)
            if not c.reason.startswith("Uncertain delivery"):
                c.pause("Uncertain delivery. Check sent mail before proceeding.")
                self.store.save(c)

    def confirm(self, ref: str, cid: int, name: str, m: Message) -> None:
        with self.store.db:
            if not self.store.record_receipt(ref, m.id):
                return
            c = self.store.get(cid)
            recipient = m.to[0].email
            c.history.append(
                Entry(
                    id=m.id,
                    email=recipient,
                    thread=m.thread_id,
                    date=m.date,
                    text=m.text,
                    action=name,
                    parent=m.in_reply_to,
                )
            )
            c.turns += 1
            if c.status == "open" or c.reason.startswith("Uncertain delivery"):
                c.resume("Sent " + name)
            if (
                recipient == c.history[0].email
                and c.history[-2].action == ""
                and c.history[-2].email == recipient
                or WRITES[name].outcome == "final"
            ):
                c.deadline = None
                c.unanswered_since = None
            c.instruction = ""
            self.store.event(cid, "receipt", m.id)
            self.store.save(c)

    def receipt_options(self, cid: int) -> list[Message]:
        return [
            m
            for r in self.store.uncertain(cid)
            for m in self.matching_mail(r["payload"])
        ]

    def matching_mail(self, payload: Record) -> list[Message]:
        return [m for m in self.store.mail() if matches(m, payload)]

    def select_receipt(self, cid: int, rev: int, hold: str, mid: str) -> None:
        self.store.check_hold(cid, rev, hold)
        for row in self.store.uncertain(cid):
            for receipt in self.matching_mail(row["payload"]):
                if receipt.id == mid:
                    self.confirm(row["id"], cid, row["action"], receipt)
                    return
        raise ValueError("Unverified receipt")

    def reconcile(self) -> None:
        for row in self.store.uncertain():
            found = self.matching_mail(row["payload"])
            if len(found) == 1:
                self.confirm(row["id"], row["case_id"], row["action"], found[0])
            else:
                self.uncertain(row["case_id"])


def matches(m: Message, payload: Record) -> bool:
    return (
        m.direction == "outbound"
        and [a.email for a in m.to] == payload["to"]
        and not m.cc
        and m.text == payload["text"]
        and m.in_reply_to == payload.get("in_reply_to")
    )
