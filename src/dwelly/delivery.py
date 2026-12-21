import json
import secrets

from .mailbox import Reader
from .models import Case, Entry, Message, Record
from .policy import render
from .tools import Action


class Delivery:
    def __init__(self, reader: Reader) -> None:
        self.reader = reader
        self.store = reader.store

    async def send(self, c: Case, a: Action) -> None:
        contacts = []
        if a.name in ("request_quote", "request_approval", "ask_owner"):
            role = "contractor" if a.name == "request_quote" else "landlord"
            contacts = await self.reader.api.contacts(role=role)
        payload = render(c, a.name, contacts)
        await self.reader.sync()
        if self.store.get(c.id).revision != c.revision:
            return
        if self.store.mail(True) or c.status != "open":
            raise ValueError("Unreviewed mail")
        ref = secrets.token_hex(6)
        payload["text"] += f"\n\nAgency ref {ref}"
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO attempts VALUES(?,?,?,?,NULL)",
                (ref, c.id, a.name, json.dumps(payload)),
            )
        try:
            receipt = await self.reader.api.send(payload)
            if not matches(receipt, payload):
                raise ValueError("Mismatched receipt")
            self.confirm(ref, c.id, a.name, receipt)
        except RuntimeError, TimeoutError, ValueError, KeyError, TypeError:
            self.uncertain(c.id)

    def uncertain(self, cid: int) -> None:
        with self.store.db:
            c = self.store.get(cid)
            if not c.reason.startswith("Uncertain delivery"):
                c.pause("Uncertain delivery. Check sent mail before proceeding.")
                self.store.save(c)

    def confirm(self, ref: str, cid: int, name: str, m: Message) -> None:
        with self.store.db:
            if not self.store.db.execute(
                "UPDATE attempts SET receipt=? WHERE id=? AND receipt IS NULL",
                (m.id, ref),
            ).rowcount:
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
            if c.reason.startswith("Uncertain delivery"):
                c.status = "open"
                c.hold = ""
            if c.status == "open":
                c.reason = "Sent " + name
                c.ready = True
            if (
                recipient == c.history[0].email
                and c.history[-2].action == ""
                and c.history[-2].email == recipient
                or name in ("notify", "refuse")
            ):
                c.deadline = None
                c.unanswered_since = None
            c.instruction = ""
            self.store.event(cid, "receipt", m.id)
            self.store.save(c)

    def receipt_options(self, cid: int) -> list[Message]:
        row = next((r for r in self.store.uncertain() if r["case_id"] == cid), None)
        if not row:
            return []
        payload = json.loads(row["payload"])
        return [m for m in self.store.mail() if matches(m, payload)]

    def select_receipt(self, cid: int, rev: int, hold: str, mid: str) -> None:
        self.store.check_hold(cid, rev, hold)
        row = next((r for r in self.store.uncertain() if r["case_id"] == cid), None)
        receipt = next((m for m in self.receipt_options(cid) if m.id == mid), None)
        if not row or not receipt:
            raise ValueError("Unverified receipt")
        self.confirm(row["id"], cid, row["action"], receipt)

    def reconcile(self) -> None:
        for row in self.store.uncertain():
            found = self.receipt_options(row["case_id"])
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
