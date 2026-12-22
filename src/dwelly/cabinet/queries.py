"""Cabinet database access: read queries and the operator's decision writes.

`CabinetQueries` opens one connection per call (Streamlit is sync and runs each call through
`asyncio.run`; one operator means low traffic, so no pool). Every write is one transaction.
The contract with the case agent: an `operator_decision` event (a run-event in `store`) whose
`data.kind` is one of `DECISION_KINDS`; `take_over` and `return_to_agent` change the status.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import asyncpg

from dwelly.cabinet.view import (
    CaseCard,
    FeedRow,
    LiveStrip,
    UsageRow,
    call_detail,
    call_title,
    event_row,
    is_overdue,
    mail_row,
    merge_feed,
)
from dwelly.mock.model_proxy import call_cost
from dwelly.store.records import Party
from dwelly.store.store import RUN_EVENT_KINDS, init_connection

logger = logging.getLogger(__name__)

DECISION_KINDS = ("instruction", "send_text", "approve", "decline", "close")
# These decisions mean nothing without the operator's words.
TEXT_KINDS = ("instruction", "send_text")

# `quote_amount`: the latest `quote` while no approval (the landlord's `approval` event, or an
# operator `approve` decision) came after it; the shapes are those of `Store.record_quote`.
# `author`: who wrote the case's first inbound email; `waiting_name`: the awaited party's name.
CARD_SQL = """
    SELECT c.id, c.title, c.urgency, c.status, c.summary, c.deadline, c.waiting_for,
        c.waiting_party, c.waiting_since, c.property_id, c.claimed_by IS NOT NULL AS running,
        (SELECT max(e.sim_time) FROM events e WHERE e.case_id = c.id) AS last_activity,
        (SELECT max(e.sim_time) FROM events e WHERE e.case_id = c.id AND e.kind = 'handover')
            AS handed_at,
        (SELECT coalesce(m.body->'from'->>'name', m.body->'from'->>'email')
           FROM case_messages cm JOIN messages m ON m.id = cm.message_id
          WHERE cm.case_id = c.id AND m.direction = 'inbound'
          ORDER BY m.date, m.id LIMIT 1) AS author,
        (SELECT p.name FROM case_parties p
          WHERE p.case_id = c.id AND lower(p.email) = lower(c.waiting_party)) AS waiting_name,
        (SELECT q.data FROM events q WHERE q.case_id = c.id AND q.kind = 'quote'
           AND NOT EXISTS (
               SELECT 1 FROM events a WHERE a.case_id = c.id AND a.seq > q.seq
                 AND (a.kind = 'approval'
                      OR (a.kind = 'operator_decision' AND a.data->>'kind' = 'approve')))
         ORDER BY q.seq DESC LIMIT 1) AS quote
    FROM cases c"""

# Property addresses come from the contact snapshot stored with the parties (`case_parties`).
ADDRESS_SQL = """
    SELECT DISTINCT ON (property_id) property_id AS id, address
    FROM case_parties
    WHERE property_id = ANY($1::text[]) AND address IS NOT NULL
    ORDER BY property_id, case_id DESC"""

# Cases that need a run (a run-event newer than `handled_upto`) and that no run holds.
QUEUED_SQL = """
    SELECT count(*) FROM cases c
    WHERE c.status IN ('open', 'waiting') AND c.claimed_by IS NULL
      AND EXISTS (SELECT 1 FROM events e WHERE e.case_id = c.id
                  AND e.seq > c.handled_upto AND e.kind = ANY($1))"""


@dataclass(frozen=True)
class Overview:
    """All cards, the simulated "now" (None before any mail) and the known property addresses."""

    now: datetime | None
    cards: list[CaseCard]
    addresses: dict[str, str]


@dataclass(frozen=True)
class TimelineItem:
    """One line of a case's timeline: an email (kind inbound/outbound) or an event (its kind)."""

    when: datetime | None
    kind: str
    title: str
    text: str
    data: dict[str, Any]
    thread_id: str | None = None
    message_id: str | None = None
    sender: str | None = None
    sender_name: str | None = None
    recipients: list[str] | None = None
    suspicious: bool = False
    risk_reason: str | None = None


@dataclass(frozen=True)
class CallRow:
    """A model call of the case, with its full request and response."""

    id: int
    case_id: int | None
    purpose: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int
    error: str | None
    cost: float
    request: dict[str, Any]
    response: dict[str, Any]


@dataclass(frozen=True)
class CaseDetail:
    """Everything the case page shows."""

    now: datetime | None
    card: CaseCard
    parties: list[Party]
    timeline: list[TimelineItem]
    addresses: dict[str, str]  # property id → address, when the cabinet knows it


def amount_of(quote: dict[str, Any] | None) -> float | None:
    """The amount of a `quote` event's data, if it has a usable one."""
    if not quote:
        return None
    try:
        return float(quote["amount"])
    except KeyError, TypeError, ValueError:
        return None


def card_of(row: asyncpg.Record) -> CaseCard:
    """A `CARD_SQL` row as a `CaseCard`."""
    return CaseCard(
        id=row["id"],
        title=row["title"],
        urgency=row["urgency"],
        status=row["status"],
        summary=row["summary"],
        deadline=row["deadline"],
        waiting_for=row["waiting_for"],
        last_activity=row["last_activity"],
        quote_amount=amount_of(row["quote"]),
        author=row["author"],
        waiting_party=row["waiting_party"],
        waiting_name=row["waiting_name"],
        waiting_since=row["waiting_since"],
        handed_at=row["handed_at"],
        property_id=row["property_id"],
        running=row["running"],
    )


class CabinetQueries:
    """Reads for the cabinet pages and the operator's decisions. `schema` is for tests."""

    def __init__(self, database_url: str, schema: str | None = None) -> None:
        self.database_url = database_url
        self.schema = schema

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[asyncpg.Connection]:
        """One short-lived connection with `jsonb` decoded to Python values."""
        server_settings = {"search_path": self.schema} if self.schema else None
        connection = await asyncpg.connect(
            self.database_url, server_settings=server_settings, timeout=10
        )
        try:
            await init_connection(connection)
            yield connection
        finally:
            await connection.close()

    # --- reads -------------------------------------------------------------------------------

    async def overview(self) -> Overview:
        """Every case as a card (unordered; the app orders them), the sim "now", the addresses."""
        async with self.connect() as connection:
            now = await connection.fetchval("SELECT max(date) FROM messages")
            rows = await connection.fetch(CARD_SQL)
            addresses = await self.fetch_addresses(
                connection, [row["property_id"] for row in rows]
            )
        return Overview(now, [card_of(row) for row in rows], addresses)

    async def fetch_addresses(
        self, connection: asyncpg.Connection, property_ids: list[str | None]
    ) -> dict[str, str]:
        """Property id → address, from the stored contact snapshots; unknown ids are left out."""
        ids = sorted({i for i in property_ids if i})
        if not ids:
            return {}
        rows = await connection.fetch(ADDRESS_SQL, ids)
        return {row["id"]: row["address"].strip() for row in rows if row["address"]}

    async def live_strip(self) -> LiveStrip:
        """The live page's "now": sim time, triage queue, run queue, running cases, cost per purpose."""
        async with self.connect() as connection:
            now = await connection.fetchval("SELECT max(date) FROM messages")
            untriaged = await connection.fetchval(
                "SELECT count(*) FROM messages "
                "WHERE direction = 'inbound' AND triaged_at IS NULL"
            )
            queued = await connection.fetchval(QUEUED_SQL, RUN_EVENT_KINDS)
            running = await connection.fetch(
                "SELECT id FROM cases WHERE claimed_by IS NOT NULL ORDER BY id"
            )
            cards = [card_of(r) for r in await connection.fetch(CARD_SQL)]
            usage = await connection.fetch(
                "SELECT purpose, model, sum(prompt_tokens) AS prompt, "
                "sum(completion_tokens) AS completion FROM model_calls GROUP BY purpose, model"
            )
        cost: dict[str, float] = {}
        for r in usage:
            cost[r["purpose"]] = cost.get(r["purpose"], 0.0) + call_cost(
                r["model"], r["prompt"], r["completion"]
            )
        overdue = sum(is_overdue(card, now) for card in cards)
        return LiveStrip(
            now, untriaged, queued, [r["id"] for r in running], cost, overdue
        )

    async def feed(
        self,
        limit: int = 80,
        case_id: int | None = None,
        groups: list[str] | None = None,
    ) -> list[FeedRow]:
        """Everything that happened, newest first: mail, events and model calls (see `merge_feed`).

        Each source gives its newest `limit` rows (of the case, when given); the merge cuts again.
        Model calls are read without their request (heavy): `call` loads one in full.
        """
        async with self.connect() as connection:
            mail = await connection.fetch(
                "SELECT m.inserted_at, m.direction, m.body, m.suspicious, "
                "(SELECT min(cm.case_id) FROM case_messages cm WHERE cm.message_id = m.id) "
                "AS case_id FROM messages m "
                "WHERE $2::bigint IS NULL OR EXISTS (SELECT 1 FROM case_messages cm "
                "WHERE cm.message_id = m.id AND cm.case_id = $2) "
                "ORDER BY m.inserted_at DESC, m.id DESC LIMIT $1",
                limit,
                case_id,
            )
            events = await connection.fetch(
                "SELECT created_at, case_id, kind, text, data FROM events "
                "WHERE kind NOT IN ('send_started', 'sent') "
                "AND ($2::bigint IS NULL OR case_id = $2) ORDER BY seq DESC LIMIT $1",
                limit,
                case_id,
            )
            calls = await connection.fetch(
                "SELECT * FROM (SELECT id, created_at, case_id, purpose, model, response, "
                "prompt_tokens, completion_tokens, latency_ms, error, "
                "CASE WHEN run_id IS NULL THEN NULL "
                "ELSE row_number() OVER (PARTITION BY run_id ORDER BY id) END AS step "
                "FROM model_calls WHERE $2::bigint IS NULL OR case_id = $2) c "
                "ORDER BY id DESC LIMIT $1",
                limit,
                case_id,
            )
            addresses = await self.fetch_addresses(
                connection,
                [
                    r["property_id"]
                    for r in await connection.fetch("SELECT property_id FROM cases")
                ],
            )
        rows: list[FeedRow] = [
            mail_row(
                r["inserted_at"],
                r["case_id"],
                r["direction"],
                r["body"],
                r["suspicious"],
            )
            for r in mail
        ]
        for r in events:
            row = event_row(
                r["created_at"],
                r["case_id"],
                r["kind"],
                r["text"],
                r["data"],
                addresses,
            )
            if row is not None:
                rows.append(row)
        rows += [feed_call_row(r) for r in calls]
        return merge_feed(rows, groups, case_id, limit)

    async def call(self, call_id: int) -> CallRow | None:
        """One model call in full (request and response), for the live page's inspector."""
        async with self.connect() as connection:
            row = await connection.fetchrow(
                "SELECT * FROM model_calls WHERE id = $1", call_id
            )
        return None if row is None else call_row(row)

    async def case_detail(self, case_id: int) -> CaseDetail | None:
        """The case page: header, parties, one timeline of mail and events."""
        async with self.connect() as connection:
            row = await connection.fetchrow(CARD_SQL + " WHERE c.id = $1", case_id)
            if row is None:
                return None
            now = await connection.fetchval("SELECT max(date) FROM messages")
            parties = await connection.fetch(
                "SELECT email, role, name, phone, property_id, address, approval_limit "
                "FROM case_parties WHERE case_id = $1 ORDER BY email",
                case_id,
            )
            mail = await connection.fetch(
                "SELECT m.id, m.thread_id, m.direction, m.date, m.body, m.suspicious, "
                "m.risk_reason FROM case_messages cm JOIN messages m ON m.id = cm.message_id "
                "WHERE cm.case_id = $1",
                case_id,
            )
            events = await connection.fetch(
                "SELECT seq, kind, text, data, sim_time FROM events WHERE case_id = $1 "
                "ORDER BY seq",
                case_id,
            )
            addresses = await self.fetch_addresses(connection, [row["property_id"]])
        return CaseDetail(
            now=now,
            card=card_of(row),
            parties=[Party(**dict(party)) for party in parties],
            timeline=build_timeline(mail, events),
            addresses=addresses,
        )

    async def case_status(self, case_id: int) -> str | None:
        """A case's status (cheap, for the decision panel); None if it does not exist."""
        async with self.connect() as connection:
            return await connection.fetchval(
                "SELECT status FROM cases WHERE id = $1", case_id
            )

    async def case_calls(self, case_id: int) -> list[CallRow]:
        """The case's model calls with full request and response (heavy: loaded on demand)."""
        async with self.connect() as connection:
            rows = await connection.fetch(
                "SELECT * FROM model_calls WHERE case_id = $1 ORDER BY id", case_id
            )
        return [call_row(row) for row in rows]

    async def usage(self) -> list[UsageRow]:
        """Calls, tokens and estimated cost per model and purpose, over all stored calls."""
        async with self.connect() as connection:
            rows = await connection.fetch(
                "SELECT model, purpose, count(*) AS calls, sum(prompt_tokens) AS prompt, "
                "sum(completion_tokens) AS completion FROM model_calls "
                "GROUP BY model, purpose ORDER BY model, purpose"
            )
        return [
            UsageRow(
                r["model"],
                r["purpose"],
                r["calls"],
                r["prompt"],
                r["completion"],
                call_cost(r["model"], r["prompt"], r["completion"]),
            )
            for r in rows
        ]

    # --- decisions: each is one transaction ------------------------------------------------------

    async def send_targets(self, case_id: int) -> tuple[list[str], str | None]:
        """Who "send this text" may go to: the case's parties, and the default (the first email's author)."""
        async with self.connect() as connection:
            parties = await connection.fetch(
                "SELECT email FROM case_parties WHERE case_id = $1 ORDER BY email",
                case_id,
            )
            first = await connection.fetchval(
                "SELECT m.body->'from'->>'email' FROM case_messages cm "
                "JOIN messages m ON m.id = cm.message_id "
                "WHERE cm.case_id = $1 AND m.direction = 'inbound' "
                "ORDER BY m.date, m.id LIMIT 1",
                case_id,
            )
        return [row["email"] for row in parties], first

    async def decide(
        self,
        case_id: int,
        kind: str,
        text: str = "",
        amount: float | None = None,
        to: str | None = None,
    ) -> None:
        """Record an `operator_decision`; a case that needed a person goes back to `open`.

        `approve` may carry an `amount`; without it the agent approves the current quote.
        `send_text` carries `to`, which must be one of the case's parties.
        """
        if kind not in DECISION_KINDS:
            raise ValueError(f"unknown decision kind {kind!r}")
        if kind in TEXT_KINDS and not text.strip():
            raise ValueError(f"a {kind} decision needs text")
        data: dict[str, Any] = {"kind": kind}
        if amount is not None and kind == "approve":
            data["amount"] = amount
        async with self.connect() as connection, connection.transaction():
            status = await self.lock_case(connection, case_id)
            if kind == "send_text":
                data["to"] = await self.party_address(connection, case_id, to)
            if status in ("manual", "closed"):
                hint = " (return it to the agent first)" if status == "manual" else ""
                raise ValueError(f"case {case_id} is {status}{hint}")
            await self.write_event(connection, case_id, "operator_decision", text, data)
            await self.set_status(connection, case_id, "open", {"needs_operator"})

    async def take_over(self, case_id: int) -> None:
        """The operator handles the case: status `manual`, which the dispatcher never runs."""
        async with self.connect() as connection, connection.transaction():
            status = await self.lock_case(connection, case_id)
            if status == "manual":
                return
            if status == "closed":
                raise ValueError(f"case {case_id} is closed")
            await self.write_event(connection, case_id, "take_over")
            await connection.execute(
                "UPDATE cases SET status = 'manual', updated_at = now() WHERE id = $1",
                case_id,
            )

    async def close_manual(self, case_id: int, text: str = "") -> None:
        """Close a `manual` case the operator solved themselves (no agent run, no decision event)."""
        async with self.connect() as connection, connection.transaction():
            status = await self.lock_case(connection, case_id)
            if status != "manual":
                raise ValueError(f"case {case_id} is {status}, not manual")
            await self.write_event(connection, case_id, "operator_closed", text)
            await connection.execute(
                "UPDATE cases SET status = 'closed', waiting_for = NULL, updated_at = now() "
                "WHERE id = $1",
                case_id,
            )

    async def return_to_agent(self, case_id: int, text: str = "") -> None:
        """Give a `manual` case back: status `open` plus an `instruction` decision."""
        async with self.connect() as connection, connection.transaction():
            status = await self.lock_case(connection, case_id)
            if status != "manual":
                raise ValueError(f"case {case_id} is {status}, not manual")
            await self.write_event(
                connection, case_id, "operator_decision", text, {"kind": "instruction"}
            )
            await self.set_status(connection, case_id, "open", {"manual"})

    async def not_suspicious(self, case_id: int, message_id: str) -> None:
        """Clear a message's `suspicious` flag (the reason stays) and record who did it and when."""
        async with self.connect() as connection, connection.transaction():
            await self.lock_case(connection, case_id)
            linked = await connection.fetchval(
                "SELECT 1 FROM case_messages WHERE case_id = $1 AND message_id = $2",
                case_id,
                message_id,
            )
            if linked is None:
                raise ValueError(f"message {message_id} is not in case {case_id}")
            await connection.execute(
                "UPDATE messages SET suspicious = false WHERE id = $1", message_id
            )
            await self.write_event(
                connection,
                case_id,
                "not_suspicious",
                "Operator cleared the suspicious flag",
                {"message_id": message_id, "by": "operator"},
            )

    # --- helpers inside a decision's transaction ---------------------------------------------

    async def party_address(
        self, connection: asyncpg.Connection, case_id: int, address: str | None
    ) -> str:
        """The stored spelling of `address` if it is a party of the case, else `ValueError`."""
        found = await connection.fetchval(
            "SELECT email FROM case_parties WHERE case_id = $1 AND lower(email) = lower($2)",
            case_id,
            address or "",
        )
        if found is None:
            raise ValueError("send_text needs a recipient who is a party of the case")
        return found

    async def lock_case(self, connection: asyncpg.Connection, case_id: int) -> str:
        """Lock the case row and return its status; `LookupError` if it does not exist."""
        status = await connection.fetchval(
            "SELECT status FROM cases WHERE id = $1 FOR UPDATE", case_id
        )
        if status is None:
            raise LookupError(f"case {case_id} does not exist")
        return status

    async def write_event(
        self,
        connection: asyncpg.Connection,
        case_id: int,
        kind: str,
        text: str = "",
        data: dict[str, Any] | None = None,
    ) -> None:
        """Insert an event stamped with the sim time (the latest mail date), when known."""
        await connection.execute(
            "INSERT INTO events (case_id, kind, text, data, sim_time) "
            "VALUES ($1, $2, $3, $4, (SELECT max(date) FROM messages))",
            case_id,
            kind,
            text,
            data or {},
        )

    async def set_status(
        self,
        connection: asyncpg.Connection,
        case_id: int,
        new: str,
        only_from: set[str],
    ) -> None:
        """Change the status when it is one of `only_from`; the stop reason is cleared with it."""
        await connection.execute(
            "UPDATE cases SET status = $2, waiting_for = NULL, updated_at = now() "
            "WHERE id = $1 AND status = ANY($3)",
            case_id,
            new,
            list(only_from),
        )


def build_timeline(
    mail: list[asyncpg.Record], events: list[asyncpg.Record]
) -> list[TimelineItem]:
    """Merge a case's emails and events by sim time.

    An `email` event only links an email to the case, so the email itself is shown instead.
    An event without a sim time takes the time of the one before it.
    """
    items: list[TimelineItem] = []
    for row in mail:
        body = row["body"]
        items.append(
            TimelineItem(
                when=row["date"],
                kind=row["direction"],
                title=body.get("subject", ""),
                text=body.get("text", ""),
                data={},
                thread_id=row["thread_id"],
                message_id=row["id"],
                sender=body["from"]["email"],
                sender_name=body["from"].get("name"),
                recipients=[a["email"] for a in body["to"] + body["cc"]],
                suspicious=row["suspicious"],
                risk_reason=row["risk_reason"],
            )
        )
    last: datetime | None = None
    for event in events:
        last = event["sim_time"] or last
        if event["kind"] == "email":
            continue
        items.append(
            TimelineItem(
                when=last,
                kind=event["kind"],
                title="",
                text=event["text"],
                data=event["data"],
            )
        )
    return sorted(items, key=lambda item: item.when.timestamp() if item.when else 0.0)


def call_row(row: asyncpg.Record) -> CallRow:
    """A `model_calls` row for the case page."""
    return CallRow(
        id=row["id"],
        case_id=row["case_id"],
        purpose=row["purpose"],
        model=row["model"],
        prompt_tokens=row["prompt_tokens"],
        completion_tokens=row["completion_tokens"],
        latency_ms=row["latency_ms"],
        error=row["error"],
        cost=call_cost(row["model"], row["prompt_tokens"], row["completion_tokens"]),
        request=row["request"],
        response=row["response"],
    )


def feed_call_row(row: asyncpg.Record) -> FeedRow:
    """A model call (without its request) as a feed row."""
    cost = call_cost(row["model"], row["prompt_tokens"], row["completion_tokens"])
    return FeedRow(
        at=row["created_at"],
        case_id=row["case_id"],
        group="model",
        icon=":material/psychology:",
        title=call_title(row["purpose"], row["response"], row["step"]),
        detail=call_detail(
            row["prompt_tokens"],
            row["completion_tokens"],
            row["latency_ms"],
            cost,
            row["error"],
        ),
        call_id=row["id"],
    )
