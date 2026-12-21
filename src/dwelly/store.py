"""The agent's memory: Postgres through an `asyncpg` pool (tables in `schema.sql`).

Methods are short transactions. Rows come back as small dataclasses or wire models.
`MailboxSync` writes mail; the dispatcher (later) claims cases through it.
"""

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from importlib import resources
from typing import Any, Self

import asyncpg

from dwelly.model_client import CallRecord
from dwelly.wire import Message, parse_time

logger = logging.getLogger(__name__)

CURSOR_KEY = "cursor"
# Events of these kinds make a case need a run (linked email, operator decision).
RUN_EVENT_KINDS = ["email", "decision"]
# Case urgency, most urgent first: the claim order. `schema.sql` has the same list in a CHECK;
# a test keeps them equal. Phase 4's `policy.py` imports this.
URGENCIES = ("emergency", "urgent", "routine")
# Any two sessions applying the schema take turns (a made-up constant key).
SCHEMA_LOCK_KEY = 7_203_001
# Statuses the agent works on; `manual`, `needs_operator` and `closed` are not its cases.
RUNNABLE_STATUSES = ["open", "waiting"]


@dataclass(frozen=True)
class CaseRun:
    """A claimed case; `last_seq` is the newest run-event it had at the claim."""

    id: int
    title: str
    urgency: str
    deadline: datetime | None
    last_seq: int


@dataclass(frozen=True)
class StoredCall:
    """A `model_calls` row: the call record plus the case it was for and any error text."""

    record: CallRecord
    case_id: int | None
    error: str | None


async def init_connection(connection: asyncpg.Connection) -> None:
    """Let `jsonb` take and return plain Python values."""
    await connection.set_type_codec(
        "jsonb",
        encoder=json.dumps,
        decoder=json.loads,
        schema="pg_catalog",
        format="text",
    )


async def read_schema() -> str:
    """`schema.sql` ships next to this module; read it off the event loop."""
    path = resources.files("dwelly").joinpath("schema.sql")
    return await asyncio.to_thread(path.read_text, encoding="utf-8")


def strip_nul(value: Any) -> Any:
    """`value` (parsed JSON) without `\\x00` in any string, keys included. Pure."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, list):
        return [strip_nul(item) for item in value]
    if isinstance(value, dict):
        return {strip_nul(key): strip_nul(item) for key, item in value.items()}
    return value


class Store:
    """All database access of the agent. Use `Store.open(url)`; `schema` puts every table in that schema (tests).

    Several processes may share one database: claims and the schema step are safe against that.
    """

    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool

    @classmethod
    async def open(cls, database_url: str, schema: str | None = None) -> Self:
        """Connect, apply `schema.sql`, return the store; the pool is closed again if that fails."""
        server_settings = {"search_path": schema} if schema else None
        pool = await asyncpg.create_pool(
            database_url,
            init=init_connection,
            server_settings=server_settings,
            min_size=1,
            max_size=10,
        )
        store = cls(pool)
        try:
            await store.apply_schema()
        except BaseException:
            await pool.close()
            raise
        return store

    async def close(self) -> None:
        """Close the pool."""
        await self.pool.close()

    async def apply_schema(self) -> None:
        """Run `schema.sql` in one transaction under an advisory lock; idempotent, safe at every start."""
        sql = await read_schema()
        async with self.pool.acquire() as connection, connection.transaction():
            await connection.execute(
                "SELECT pg_advisory_xact_lock($1)", SCHEMA_LOCK_KEY
            )
            await connection.execute(sql)

    # --- mail ------------------------------------------------------------------------------

    async def insert_messages(self, page: list[Message], cursor: str) -> list[str]:
        """Store the messages once each and the cursor, in one transaction.

        Already stored ids are skipped, so re-reading a page is harmless. Returns the ids of the
        newly stored inbound messages, in page order (outbound ones are stored but not returned).
        """
        # Postgres rejects NUL in text and jsonb: such a message would fail on every poll.
        bodies = [m.model_dump(by_alias=True, mode="json") for m in page]
        cleaned = [strip_nul(body) for body in bodies]
        new_inbound: list[str] = []
        async with self.pool.acquire() as connection, connection.transaction():
            for body, clean in zip(bodies, cleaned, strict=True):
                inserted = await connection.fetchval(
                    "INSERT INTO messages (id, thread_id, direction, date, body) "
                    "VALUES ($1, $2, $3, $4, $5) ON CONFLICT (id) DO NOTHING RETURNING id",
                    clean["id"],
                    clean["thread_id"],
                    clean["direction"],
                    parse_time(clean["date"]),
                    clean,
                )
                if inserted is None:
                    continue
                if clean != body:
                    logger.warning(
                        "store: removed NUL characters from message %s", clean["id"]
                    )
                if clean["direction"] == "inbound":
                    new_inbound.append(clean["id"])
            await connection.execute(
                "INSERT INTO kv (key, value) VALUES ($1, $2) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                CURSOR_KEY,
                cursor,
            )
        return new_inbound

    async def cursor(self) -> str | None:
        """The saved mail cursor; None before the first poll or after `reset_cursor`."""
        return await self.pool.fetchval(
            "SELECT value FROM kv WHERE key = $1", CURSOR_KEY
        )

    async def reset_cursor(self) -> None:
        """Forget the cursor so the next poll starts from the beginning (stored mail stays)."""
        await self.pool.execute("DELETE FROM kv WHERE key = $1", CURSOR_KEY)

    async def message(self, message_id: str) -> Message | None:
        """A stored message, or None."""
        body = await self.pool.fetchval(
            "SELECT body FROM messages WHERE id = $1", message_id
        )
        return None if body is None else Message.model_validate(body)

    async def message_ids(self) -> list[str]:
        """All stored ids, oldest first."""
        rows = await self.pool.fetch("SELECT id FROM messages ORDER BY date, id")
        return [row["id"] for row in rows]

    async def sim_now(self) -> datetime | None:
        """The latest message date seen. It never goes back, even if the mock clock restarts."""
        return await self.pool.fetchval("SELECT max(date) FROM messages")

    # --- cases and events --------------------------------------------------------------------

    async def add_case(
        self,
        title: str,
        urgency: str = "routine",
        deadline: datetime | None = None,
        status: str = "open",
    ) -> int:
        """Create a case; returns its id. It has no events yet, so it needs no run."""
        return await self.pool.fetchval(
            "INSERT INTO cases (title, urgency, deadline, status) "
            "VALUES ($1, $2, $3, $4) RETURNING id",
            title,
            urgency,
            deadline,
            status,
        )

    async def add_event(
        self,
        case_id: int,
        kind: str,
        text: str = "",
        data: dict[str, Any] | None = None,
        sim_time: datetime | None = None,
    ) -> int:
        """Append an event to a case; returns its global `seq`. Kinds `email` and `decision` make the case need a run."""
        return await self.pool.fetchval(
            "INSERT INTO events (case_id, kind, text, data, sim_time) "
            "VALUES ($1, $2, $3, $4, $5) RETURNING seq",
            case_id,
            kind,
            text,
            data or {},
            sim_time,
        )

    async def claim_case(self, run_id: str) -> CaseRun | None:
        """Claim the most urgent free case that needs a run (run-events newer than `handled_upto`).

        One short transaction, no lock held afterwards: `claimed_by` keeps others away.
        There is no timeout; whoever starts runs releases the claim (`finish_case`,
        `release_claim`), and a restart releases all (`release_all_claims`).
        Order: urgency (`URGENCIES`), earliest deadline, oldest case. None when nothing is due.
        """
        row = await self.pool.fetchrow(
            """
            UPDATE cases SET claimed_by = $3, updated_at = now()
            WHERE id = (
                SELECT c.id FROM cases c
                CROSS JOIN LATERAL (
                    SELECT max(seq) AS last_seq FROM events
                    WHERE case_id = c.id AND kind = ANY($1)
                ) e
                WHERE c.status = ANY($2) AND e.last_seq > c.handled_upto
                  AND c.claimed_by IS NULL
                ORDER BY array_position($4::text[], c.urgency), c.deadline NULLS LAST, c.id
                LIMIT 1
                FOR UPDATE OF c SKIP LOCKED
            )
            RETURNING id, title, urgency, deadline,
                (SELECT max(seq) FROM events
                 WHERE case_id = cases.id AND kind = ANY($1)) AS last_seq
            """,
            RUN_EVENT_KINDS,
            RUNNABLE_STATUSES,
            run_id,
            list(URGENCIES),
        )
        return None if row is None else CaseRun(**dict(row))

    async def finish_case(self, case_id: int, run_id: str, seen_upto: int) -> bool:
        """End a run: `handled_upto` moves to `seen_upto` and the claim is cleared.

        Does nothing (returns False) unless `run_id` holds the claim. `handled_upto` never
        goes back. Events added during the run have a higher `seq`, so the case needs a run again.
        """
        result = await self.pool.execute(
            "UPDATE cases SET handled_upto = greatest(handled_upto, $3), "
            "claimed_by = NULL, updated_at = now() WHERE id = $1 AND claimed_by = $2",
            case_id,
            run_id,
            seen_upto,
        )
        return result == "UPDATE 1"

    async def release_claim(self, case_id: int, run_id: str) -> bool:
        """Give the case back without marking anything handled (a failed or cancelled run)."""
        result = await self.pool.execute(
            "UPDATE cases SET claimed_by = NULL, updated_at = now() "
            "WHERE id = $1 AND claimed_by = $2",
            case_id,
            run_id,
        )
        return result == "UPDATE 1"

    async def release_all_claims(self) -> int:
        """Clear every claim; at service start nobody else can be running them."""
        result = await self.pool.execute(
            "UPDATE cases SET claimed_by = NULL WHERE claimed_by IS NOT NULL"
        )
        return int(result.rsplit(" ", 1)[1])

    # --- model calls ---------------------------------------------------------------------------

    async def record_model_call(
        self, record: CallRecord, case_id: int | None = None, error: str | None = None
    ) -> None:
        """Store one model call in full; `error` is set for a call that failed after the model answered."""
        await self.pool.execute(
            "INSERT INTO model_calls (call_id, purpose, model, case_id, request, response, "
            "prompt_tokens, completion_tokens, latency_ms, error) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)",
            record.call_id,
            record.purpose,
            record.model,
            case_id,
            record.request,
            record.response,
            record.prompt_tokens,
            record.completion_tokens,
            record.latency_ms,
            error,
        )

    async def model_calls(self) -> list[StoredCall]:
        """All stored model calls, oldest first."""
        rows = await self.pool.fetch("SELECT * FROM model_calls ORDER BY id")
        return [
            StoredCall(
                record=CallRecord(
                    call_id=row["call_id"],
                    purpose=row["purpose"],
                    model=row["model"],
                    request=row["request"],
                    response=row["response"],
                    prompt_tokens=row["prompt_tokens"],
                    completion_tokens=row["completion_tokens"],
                    latency_ms=row["latency_ms"],
                ),
                case_id=row["case_id"],
                error=row["error"],
            )
            for row in rows
        ]
