"""Prices in integer microdollars. Standard Claude pricing."""

import logging
import sqlite3
from pathlib import Path

from .mailbox import Record

MODEL = "claude-haiku-4-5-20251001"
SONNET = "claude-sonnet-4-6"
LIMIT = 18_000_000
RESERVE = 500_000  # 200K input even at 2x, plus at most 2048 output
RATES = {MODEL: (1, 200000, RESERVE), SONNET: (3, 1000000, 6100000)}
log = logging.getLogger(__name__)


class Budget:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(exist_ok=True, parents=True)
        self.db = sqlite3.connect(path)
        self.db.execute("""CREATE TABLE IF NOT EXISTS calls(
            id TEXT PRIMARY KEY, created TEXT DEFAULT CURRENT_TIMESTAMP,
            model TEXT NOT NULL, prompt INTEGER, completion INTEGER, charge INTEGER NOT NULL)""")

    def totals(self) -> Record:
        calls, pending, prompt, completion, charge = (
            self.db.execute("""SELECT count(*),count(*)-count(prompt),
        total(prompt),total(completion),total(charge) FROM calls""").fetchone()
        )
        return {
            "models": [
                r[0] for r in self.db.execute("SELECT DISTINCT model FROM calls")
            ],
            "calls": calls,
            "unconfirmed": pending,
            "input": int(prompt),
            "output": int(completion),
            "reserved_or_spent_usd": charge / 1e6,
            "limit_usd": LIMIT / 1e6,
        }

    def reserve(self, call: str, model: str = MODEL) -> bool:
        maximum = RATES[model][2]
        with self.db:
            row = self.db.execute(
                """INSERT INTO calls(id,model,charge)
            SELECT ?,?,? WHERE (SELECT coalesce(sum(charge),0) FROM calls)+?<=?
            AND (SELECT count(*) FROM calls)<150""",
                (call, model, maximum, maximum, LIMIT),
            )
            return row.rowcount == 1

    def settle(self, call: str, usage: Record) -> bool:
        model = self.db.execute(
            "SELECT model FROM calls WHERE id=?", (call,)
        ).fetchone()[0]
        price, context, _ = RATES[model]
        p, c = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if (
            type(p) is not int
            or type(c) is not int
            or not 0 <= p <= context
            or not 0 <= c <= 2048
        ):
            return False
        with self.db:
            self.db.execute(
                "UPDATE calls SET prompt=?,completion=?,charge=? WHERE id=? AND prompt IS NULL",
                (p, c, price * (p + 5 * c), call),
            )
        log.info("Claude %s input=%d output=%d totals=%s", call, p, c, self.totals())
        return True
