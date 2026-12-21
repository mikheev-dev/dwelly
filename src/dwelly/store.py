"""One event loop owns this connection. Transactions never span awaits."""

import json
import sqlite3
from datetime import datetime

from .models import Case, Message, Record
from .policy import HOURS, RANK, deadline

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);
CREATE TABLE IF NOT EXISTS messages(id TEXT UNIQUE, body TEXT, pending INTEGER);
CREATE TABLE IF NOT EXISTS cases(id INTEGER PRIMARY KEY, body TEXT);
CREATE TABLE IF NOT EXISTS attempts(id TEXT PRIMARY KEY,case_id INTEGER REFERENCES cases, action TEXT, payload TEXT, receipt TEXT);
CREATE TABLE IF NOT EXISTS events(case_id INTEGER, kind TEXT, detail TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS usage(id TEXT PRIMARY KEY,case_id INTEGER,body TEXT);
PRAGMA user_version=1;
"""


class Store:
    def __init__(self, path: str, identity: str) -> None:
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        if self.db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1):
            raise ValueError("Unsupported database")
        self.db.executescript(SCHEMA)
        if self.meta("identity") not in ("", identity):
            raise ValueError("Use a fresh database for a different mailbox")
        with self.db:
            self.set_meta("identity", identity)
            policy = json.dumps(HOURS, sort_keys=True)
            if self.meta("windows") != policy:
                for c in self.cases():
                    if c.status != "closed" and c.unanswered_since:
                        c.deadline = deadline(c.unanswered_since, c.urgency)
                        self.save(c)
                self.set_meta("windows", policy)

    def meta(self, key: str) -> str:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else ""

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))

    def ingest(self, messages: list[Message], cursor: str) -> None:
        with self.db:
            for m in messages:
                self.db.execute(
                    "INSERT OR IGNORE INTO messages VALUES (?,?,?)",
                    (
                        m.id,
                        m.model_dump_json(by_alias=True),
                        int(m.direction == "inbound"),
                    ),
                )
                if not self.meta("now") or m.date > datetime.fromisoformat(
                    self.meta("now")
                ):
                    self.set_meta("now", m.date.isoformat())
            self.set_meta("cursor", cursor)

    def mail(self, pending: bool = False) -> list[Message]:
        return [
            Message.model_validate_json(r[0])
            for r in self.db.execute(
                "SELECT body FROM messages WHERE pending>=? ORDER BY rowid",
                (int(pending),),
            )
        ]

    def get(self, cid: int) -> Case:
        row = self.db.execute("SELECT body FROM cases WHERE id=?", (cid,)).fetchone()
        if not row:
            raise KeyError(cid)
        return Case.model_validate_json(row[0])

    def cases(self) -> list[Case]:
        rows = [
            Case.model_validate_json(r[0])
            for r in self.db.execute("SELECT body FROM cases ORDER BY id")
        ]
        return sorted(
            rows,
            key=lambda c: (
                RANK.index(c.urgency),
                c.deadline.timestamp() if c.deadline else float("inf"),
                c.id,
            ),
        )

    def save(self, c: Case) -> None:
        if not c.id:
            c.id = self.db.execute("INSERT INTO cases DEFAULT VALUES").lastrowid
        c.revision += 1
        if c.status == "needs_operator":
            c.hold = f"{c.id}-{c.revision}"
        self.db.execute(
            "UPDATE cases SET body=? WHERE id=?", (c.model_dump_json(), c.id)
        )

    def event(self, cid: int, kind: str, detail: str) -> None:
        self.db.execute(
            "INSERT INTO events(case_id,kind,detail) VALUES(?,?,?)", (cid, kind, detail)
        )

    def log_call(self, cid: int, call: str, details: Record) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO usage VALUES(?,?,?)",
                (call, cid, json.dumps(details)),
            )

    def uncertain(self) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM attempts WHERE receipt IS NULL"
        ).fetchall()

    def order_history(self, c: Case) -> None:
        positions = {
            r["id"]: r["rowid"]
            for r in self.db.execute("SELECT id,rowid FROM messages")
        }
        c.history.sort(key=lambda h: (h.date, positions.get(h.id, len(positions) + 1)))

    def check_hold(self, cid: int, rev: int, hold: str) -> Case:
        c = self.get(cid)
        if c.status != "needs_operator" or c.revision != rev or hold != c.hold:
            raise ValueError("Stale hold")
        return c

    def link_options(self, c: Case) -> list[Case]:
        if not c.hold or len(c.history) != 1 or c.history[0].role == "unknown":
            return []
        m = c.history[0]
        return [
            other
            for other in self.cases()
            if other.id != c.id
            and other.hold
            and (c.topic == "unassigned" or other.topic == c.topic)
            and m.date >= other.history[0].date
            and not (
                other.property_id
                and c.property_id
                and other.property_id != c.property_id
            )
            and any(h.email == m.email for h in other.history)
            and all(h.id != m.id for h in other.history)
        ]

    def link(self, cid: int, rev: int, hold: str, target: int, target_rev: int) -> None:
        with self.db:
            c = self.check_hold(cid, rev, hold)
            candidate = next(
                (
                    x
                    for x in self.link_options(c)
                    if x.id == target and x.revision == target_rev
                ),
                None,
            )
            if not candidate or any(
                r["case_id"] in (cid, target) for r in self.uncertain()
            ):
                raise ValueError("Invalid link")
            candidate.history.append(c.history[0])
            self.order_history(candidate)
            candidate.urgency = min((candidate.urgency, c.urgency), key=RANK.index)
            candidate.reason = (
                f"Linked {c.history[0].id}. Review new evidence before returning."
            )
            c.status = "closed"
            c.ready = False
            c.hold = ""
            c.reason = f"Assigned to case {target}"
            self.event(target, "operator", candidate.reason)
            self.event(cid, "operator", c.reason)
            self.save(c)
            self.save(candidate)

    def decide(self, cid: int, rev: int, hold: str, instruction: str) -> None:
        with self.db:
            c = self.check_hold(cid, rev, hold)
            if any(r["case_id"] == cid for r in self.uncertain()):
                raise ValueError("Uncertain delivery")
            c.status = "open"
            c.hold = ""
            c.instruction = instruction
            c.ready = True
            c.turns = 0
            c.reason = ""
            self.event(cid, "operator", f"rev {rev} {instruction or 'retry'}")
            self.save(c)
