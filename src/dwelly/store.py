"""The agent's memory: Postgres through an `asyncpg` pool (tables in `schema.sql`).

Methods are short transactions. Rows come back as small dataclasses or wire models.
`MailboxSync` writes mail; the dispatcher (later) claims cases through it.
"""

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib import resources
from typing import Any, Literal, Self

import asyncpg

from dwelly.model_client import CallRecord
from dwelly.policy import Mail, Urgency, case_deadline, more_urgent
from dwelly.wire import Message, parse_time

logger = logging.getLogger(__name__)

CURSOR_KEY = "cursor"
POLLED_KEY = (
    "polled_at"  # real time the last stored poll started, for `reconcile_sends`
)
# Events of these kinds make a case need a run (linked email, operator decision; the cabinet
# writes `operator_decision`).
RUN_EVENT_KINDS = ["email", "decision", "operator_decision"]
# Case urgency, most urgent first: the claim order. Defined by `policy.Urgency`; `schema.sql`
# has the same list in a CHECK, and a test keeps them equal.
URGENCIES = tuple(urgency.value for urgency in Urgency)
# Any two sessions applying the schema take turns (a made-up constant key).
SCHEMA_LOCK_KEY = 7_203_001
# How long a closed case still counts as "open" for triage (a reply may reopen it).
RECENTLY_CLOSED = "1 day"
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
class Party:
    """A person involved in a case; `role` and `name` are None for an unknown sender."""

    email: str
    role: str | None = None
    name: str | None = None


@dataclass(frozen=True)
class CaseView:
    """A case as triage and the cabinet read it: header, people and the threads it spans."""

    id: int
    title: str
    urgency: str
    status: str
    summary: str
    parties: list[Party]
    property_id: str | None
    thread_ids: list[str]
    deadline: datetime | None
    waiting_for: str | None


@dataclass(frozen=True)
class StoredEvent:
    """An `events` row."""

    seq: int
    case_id: int
    kind: str
    text: str
    data: dict[str, Any]


@dataclass(frozen=True)
class CaseMail:
    """A message of a case with what triage said about it (D19), for the case agent's prompt."""

    message: Message
    suspicious: bool
    risk_reason: str | None


@dataclass(frozen=True)
class StoredQuote:
    """A contractor's price the agent recorded (a `quote` event), pointing to the email it is from."""

    seq: int
    message_id: str
    contractor: str
    amount: float


@dataclass(frozen=True)
class StoredApproval:
    """A landlord's approval the agent recorded (an `approval` event), pointing to its email."""

    seq: int
    message_id: (
        str | None
    )  # None for an operator's approval (an `operator_decision` event)
    approver: str
    amount: float


@dataclass(frozen=True)
class Reconciliation:
    """What `Store.reconcile_sends` did with the unfinished sends of a case (D20); lists of `send_started` seqs.

    `sent`: found as an outbound copy, now linked. `failed`: no copy and sync has passed, recorded
    as `send_failed`. `not_ready`: no copy yet and sync may be behind, ask again later.
    `unknown`: the check cannot decide (several matching copies): a person must look.
    """

    sent: list[int] = field(default_factory=list)
    failed: list[int] = field(default_factory=list)
    not_ready: list[int] = field(default_factory=list)
    unknown: list[int] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        """True when every unfinished send is resolved, so a run may start."""
        return not self.not_ready and not self.unknown


def text_hash(text: str) -> str:
    """Fingerprint of an email text; `send_started` keeps it instead of the text."""
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class CaseAction:
    """One thing triage decided about an email, applied by `Store.apply_triage`.

    kind "link": the email belongs to the case (`case_id`, or a new case when None): it is
    linked, its sender added as a party, the urgency raised to `urgency` if that is higher, the
    deadline recomputed and an `email` event added (a run-event). `title`, `summary` and
    `property_id` are used only for a new case. `operator_reason` stops the case for a person.
    kind "note": only a `note` event on the existing case; the email is not linked and the case
    does not need a run (used for automatic replies).
    """

    case_id: int | None
    urgency: str
    kind: Literal["link", "note"] = "link"
    title: str = ""
    summary: str = ""
    property_id: str | None = None
    party: Party | None = None
    text: str = ""
    operator_reason: str | None = None
    data: dict[str, Any] = field(default_factory=dict)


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


CASE_VIEW_SQL = """
    SELECT c.id, c.title, c.urgency, c.status, c.summary, c.property_id, c.deadline,
        c.waiting_for,
        COALESCE((SELECT jsonb_agg(jsonb_build_object('email', p.email, 'role', p.role,
                                                       'name', p.name) ORDER BY p.email)
                  FROM case_parties p WHERE p.case_id = c.id), '[]') AS parties,
        COALESCE((SELECT array_agg(DISTINCT m.thread_id ORDER BY m.thread_id)
                  FROM case_messages cm JOIN messages m ON m.id = cm.message_id
                  WHERE cm.case_id = c.id), '{}') AS thread_ids
    FROM cases c"""


def case_view(row: asyncpg.Record) -> CaseView:
    """Build a `CaseView` from a `CASE_VIEW_SQL` row."""
    return CaseView(
        id=row["id"],
        title=row["title"],
        urgency=row["urgency"],
        status=row["status"],
        summary=row["summary"],
        parties=[Party(**party) for party in row["parties"]],
        property_id=row["property_id"],
        thread_ids=list(row["thread_ids"]),
        deadline=row["deadline"],
        waiting_for=row["waiting_for"],
    )


def mail_of(row: asyncpg.Record) -> Mail:
    """A stored message as the deadline rule sees it: who wrote it, or who it went to."""
    body = row["body"]
    if row["direction"] == "inbound":
        parties = (body["from"]["email"],)
    else:
        parties = tuple(address["email"] for address in body["to"] + body["cc"])
    return Mail(row["date"], row["direction"], parties)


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

    async def insert_messages(
        self, page: list[Message], cursor: str, polled_at: datetime | None = None
    ) -> list[str]:
        """Store the messages once each and the cursor, in one transaction.

        Already stored ids are skipped, so re-reading a page is harmless. Returns the ids of the
        newly stored inbound messages, in page order (outbound ones are stored but not returned).
        `polled_at` is when the poll that read the page started (real time); it is saved with the
        cursor so `reconcile_sends` knows how far sync has seen.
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
            if polled_at is not None:
                await connection.execute(
                    "INSERT INTO kv (key, value) VALUES ($1, $2) "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                    POLLED_KEY,
                    polled_at.isoformat(),
                )
        return new_inbound

    async def polled_at(self) -> datetime | None:
        """When the newest stored poll started (real time); None before the first."""
        value = await self.pool.fetchval(
            "SELECT value FROM kv WHERE key = $1", POLLED_KEY
        )
        return None if value is None else parse_time(value)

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

    # --- the case agent's tools ----------------------------------------------------------------

    async def case_mail(self, case_id: int) -> list[CaseMail]:
        """Every message linked to the case, all threads, oldest first, with triage's flag."""
        rows = await self.pool.fetch(
            "SELECT m.body, m.suspicious, m.risk_reason FROM case_messages cm "
            "JOIN messages m ON m.id = cm.message_id WHERE cm.case_id = $1 "
            "ORDER BY m.date, m.id",
            case_id,
        )
        return [
            CaseMail(
                Message.model_validate(row["body"]),
                row["suspicious"],
                row["risk_reason"],
            )
            for row in rows
        ]

    async def case_message(self, case_id: int, message_id: str) -> Message | None:
        """The message if it is linked to the case, else None."""
        body = await self.pool.fetchval(
            "SELECT m.body FROM case_messages cm JOIN messages m ON m.id = cm.message_id "
            "WHERE cm.case_id = $1 AND cm.message_id = $2",
            case_id,
            message_id,
        )
        return None if body is None else Message.model_validate(body)

    async def thread_emails(self, message_id: str) -> set[str] | None:
        """Every address that wrote or received mail in the thread of this message; None if unknown."""
        rows = await self.pool.fetch(
            "SELECT body FROM messages WHERE thread_id = "
            "(SELECT thread_id FROM messages WHERE id = $1)",
            message_id,
        )
        if not rows:
            return None
        emails: set[str] = set()
        for row in rows:
            body = row["body"]
            addresses = [body["from"], *body["to"], *body["cc"]]
            emails.update(address["email"].lower() for address in addresses)
        return emails

    async def record_sent(
        self,
        case_id: int,
        message: Message,
        party: Party,
        send_seq: int | None = None,
    ) -> None:
        """Store a message the agent just sent, link it to the case and add its recipient as a party.

        One transaction. A `sent` event is added (not a run-event) and the deadline is
        recomputed: the reply answers that person's waiting email (D15). Repeating it changes
        nothing, and `MailboxSync` later skips the stored message. `send_seq` is the `send_started`
        event this finishes (D20).
        """
        body = strip_nul(message.model_dump(by_alias=True, mode="json"))
        async with self.pool.acquire() as connection, connection.transaction():
            await connection.execute(
                "INSERT INTO messages (id, thread_id, direction, date, body) "
                "VALUES ($1, $2, $3, $4, $5) ON CONFLICT (id) DO NOTHING",
                body["id"],
                body["thread_id"],
                body["direction"],
                parse_time(body["date"]),
                body,
            )
            linked = await connection.fetchval(
                "INSERT INTO case_messages (case_id, message_id) VALUES ($1, $2) "
                "ON CONFLICT DO NOTHING RETURNING message_id",
                case_id,
                message.id,
            )
            await connection.execute(
                "INSERT INTO case_parties (case_id, email, role, name) VALUES ($1, $2, $3, $4) "
                "ON CONFLICT DO NOTHING",
                case_id,
                party.email,
                party.role,
                party.name,
            )
            if linked is not None:
                await connection.execute(
                    "INSERT INTO events (case_id, kind, text, data, sim_time) "
                    "VALUES ($1, 'sent', $2, $3, $4)",
                    case_id,
                    f"Sent to {party.email}: {message.subject}",
                    {"message_id": message.id, "to": party.email, "send_seq": send_seq},
                    parse_time(message.date),
                )
            await self.write_deadline(connection, case_id)

    async def thread_of(self, message_id: str) -> str | None:
        """The thread id of a stored message, None if unknown."""
        return await self.pool.fetchval(
            "SELECT thread_id FROM messages WHERE id = $1", message_id
        )

    async def begin_send(
        self,
        case_id: int,
        to: str,
        thread_id: str | None,
        subject: str | None,
        text: str,
        role: str | None = None,
        name: str | None = None,
    ) -> int:
        """Write `send_started` BEFORE the POST (D20); returns its seq. Keeps a hash of the text.

        `role` and `name` of the recipient are kept so a reconciled send adds a complete party.
        """
        sim_time = await self.sim_now()
        return await self.add_event(
            case_id,
            "send_started",
            f"Sending to {to}: {subject or '(reply)'}",
            {
                "to": to,
                "role": role,
                "name": name,
                "thread_id": thread_id,
                "text_hash": text_hash(text),
                "sim_time": sim_time.isoformat() if sim_time else None,
            },
            sim_time,
        )

    async def fail_send(self, case_id: int, send_seq: int, error: str) -> None:
        """The POST was rejected: the email was not sent (`send_failed`)."""
        await self.add_event(
            case_id,
            "send_failed",
            f"Sending failed: {error}",
            {"send_seq": send_seq, "error": error},
        )

    async def reconcile_sends(self, case_id: int) -> Reconciliation:
        """Resolve the case's `send_started` events that have no `sent` / `send_failed` (D20).

        An outbound message in `messages` with the same recipient, thread and text, dated after
        the start and not yet used by another send, is that send: it is linked and marked `sent`.
        With no copy: the first call stamps the time of the check; once a poll that started after
        it is stored (`polled_at`) the send is marked `send_failed`, before that it is `not_ready`.
        Several matching copies are `unknown`. Called at the start of every run.
        """
        events = await self.case_events(case_id)
        finished = {
            e.data.get("send_seq") for e in events if e.kind in ("sent", "send_failed")
        }
        used = {e.data["message_id"] for e in events if e.kind == "sent"}
        pending = [
            e for e in events if e.kind == "send_started" and e.seq not in finished
        ]
        result = Reconciliation()
        for event in pending:
            copies = [m for m in await self.copies_of(event) if m.id not in used]
            if len(copies) > 1:
                result.unknown.append(event.seq)
            elif copies:
                await self.record_sent(
                    case_id,
                    copies[0],
                    Party(
                        event.data["to"], event.data.get("role"), event.data.get("name")
                    ),
                    send_seq=event.seq,
                )
                used.add(copies[0].id)
                result.sent.append(event.seq)
            else:
                await self.resolve_missing(case_id, event, result)
        return result

    async def copies_of(self, event: StoredEvent) -> list[Message]:
        """Stored outbound messages that look like the send `event` started."""
        since = event.data.get("sim_time")
        rows = await self.pool.fetch(
            "SELECT body FROM messages WHERE direction = 'outbound' "
            "AND ($1::timestamptz IS NULL OR date >= $1) "
            "AND NOT EXISTS (SELECT 1 FROM case_messages cm WHERE cm.message_id = messages.id) "
            "ORDER BY date, id",
            parse_time(since) if since else None,
        )
        found = []
        for row in rows:
            message = Message.model_validate(row["body"])
            recipients = {a.email.lower() for a in [*message.to, *message.cc]}
            same_thread = (
                event.data["thread_id"] is None
                or message.thread_id == event.data["thread_id"]
            )
            if (
                event.data["to"].lower() in recipients
                and same_thread
                and text_hash(message.text) == event.data["text_hash"]
            ):
                found.append(message)
        return found

    async def resolve_missing(
        self, case_id: int, event: StoredEvent, result: Reconciliation
    ) -> None:
        """No copy of a started send: fail it once sync has passed the check, else wait."""
        checked = event.data.get("checked_at")
        if checked is None:
            await self.pool.execute(
                "UPDATE events SET data = data || $2 WHERE seq = $1",
                event.seq,
                {"checked_at": datetime.now(UTC).isoformat()},
            )
            result.not_ready.append(event.seq)
            return
        polled = await self.polled_at()
        if polled is not None and polled > parse_time(checked):
            await self.fail_send(
                case_id, event.seq, "no outbound copy found after sync"
            )
            result.failed.append(event.seq)
        else:
            result.not_ready.append(event.seq)

    async def record_quote(
        self, case_id: int, message_id: str, contractor: str, amount: float
    ) -> int:
        """Record a contractor's quote as an event that points to its email; returns the `seq`."""
        return await self.add_event(
            case_id,
            "quote",
            f"Quote of {amount:g} from {contractor}",
            {"message_id": message_id, "contractor": contractor, "amount": amount},
        )

    async def record_approval(
        self, case_id: int, message_id: str, approver: str, amount: float
    ) -> int:
        """Record the landlord's approval as an event that points to its email; returns the `seq`."""
        return await self.add_event(
            case_id,
            "approval",
            f"Approval of {amount:g} from {approver}",
            {"message_id": message_id, "approver": approver, "amount": amount},
        )

    async def case_quotes(self, case_id: int) -> list[StoredQuote]:
        """The case's recorded quotes, oldest first."""
        events = [e for e in await self.case_events(case_id) if e.kind == "quote"]
        return [
            StoredQuote(
                e.seq, e.data["message_id"], e.data["contractor"], e.data["amount"]
            )
            for e in events
        ]

    async def case_approvals(self, case_id: int) -> list[StoredApproval]:
        """The case's approvals, oldest first: the agent's `approval` events and the operator's.

        An `operator_decision` with `data.kind == "approve"` approves `data.amount`, or the quote
        recorded most recently before it; with no quote and no amount it approves nothing.
        """
        found: list[StoredApproval] = []
        latest_quote: float | None = None
        for e in await self.case_events(case_id):
            if e.kind == "quote":
                latest_quote = e.data["amount"]
            elif e.kind == "approval":
                found.append(
                    StoredApproval(
                        e.seq,
                        e.data["message_id"],
                        e.data["approver"],
                        e.data["amount"],
                    )
                )
            elif e.kind == "operator_decision" and e.data.get("kind") == "approve":
                amount = e.data.get("amount", latest_quote)
                if amount is not None:
                    found.append(StoredApproval(e.seq, None, "operator", float(amount)))
        return found

    async def end_run(
        self,
        case_id: int,
        status: str,
        summary: str,
        waiting_for: str | None = None,
        event_kind: str | None = None,
        text: str = "",
        data: dict[str, Any] | None = None,
    ) -> bool:
        """The agent's terminal step: set the case status, `summary` and `waiting_for`.

        Adds an event of `event_kind` when given (never a run-event kind). Returns False and
        changes nothing when the operator has taken the case (`manual`).
        """
        async with self.pool.acquire() as connection, connection.transaction():
            updated = await connection.fetchval(
                "UPDATE cases SET status = $2, summary = $3, waiting_for = $4, "
                "updated_at = now() WHERE id = $1 AND status <> 'manual' RETURNING id",
                case_id,
                status,
                summary,
                waiting_for,
            )
            if updated is None:
                return False
            if event_kind is not None:
                await connection.execute(
                    "INSERT INTO events (case_id, kind, text, data, sim_time) "
                    "VALUES ($1, $2, $3, $4, (SELECT max(date) FROM messages))",
                    case_id,
                    event_kind,
                    text,
                    data or {},
                )
        return True

    # --- triage ---------------------------------------------------------------------------------

    async def untriaged_inbound(self, limit: int) -> list[Message]:
        """Inbound mail not triaged yet, oldest first. Outbound mail is never triaged."""
        rows = await self.pool.fetch(
            "SELECT body FROM messages WHERE direction = 'inbound' AND triaged_at IS NULL "
            "ORDER BY date, id LIMIT $1",
            limit,
        )
        return [Message.model_validate(row["body"]) for row in rows]

    async def open_cases_for_triage(self) -> list[CaseView]:
        """Cases triage may link mail to: every case but closed ones, plus those closed in the last day.

        "Last day" is real time since the case last changed, not simulated time.
        """
        rows = await self.pool.fetch(
            CASE_VIEW_SQL + " WHERE c.status <> 'closed' "
            f"OR c.updated_at > now() - interval '{RECENTLY_CLOSED}' ORDER BY c.id"
        )
        return [case_view(row) for row in rows]

    async def case(self, case_id: int) -> CaseView | None:
        """One case as a `CaseView`, or None."""
        row = await self.pool.fetchrow(CASE_VIEW_SQL + " WHERE c.id = $1", case_id)
        return None if row is None else case_view(row)

    async def case_events(self, case_id: int) -> list[StoredEvent]:
        """A case's events, oldest first."""
        rows = await self.pool.fetch(
            "SELECT seq, case_id, kind, text, data FROM events WHERE case_id = $1 ORDER BY seq",
            case_id,
        )
        return [StoredEvent(**dict(row)) for row in rows]

    async def apply_triage(
        self,
        message_id: str,
        actions: list[CaseAction],
        note: str | None = None,
        suspicious: bool = False,
        risk_reason: str = "",
    ) -> list[int] | None:
        """Apply triage's decision for one email in one transaction and mark it triaged.

        `note` is stored on the message (`triage_note`) and `suspicious` with `risk_reason` too (D19), for the cabinet and prompts. Actions are applied in
        case id order (new cases first), so two emails touching the same cases lock them in the
        same order. Returns the ids of the cases touched in that order. None (nothing applied) when
        the email was already triaged. Any failure rolls everything back, `triaged_at` included,
        so the email is simply triaged again.
        """
        case_ids: list[int] = []
        async with self.pool.acquire() as connection, connection.transaction():
            marked = await connection.fetchval(
                "UPDATE messages SET triaged_at = now(), triage_note = $2, "
                "suspicious = $3, risk_reason = $4 "
                "WHERE id = $1 AND triaged_at IS NULL RETURNING id",
                message_id,
                note,
                suspicious,
                risk_reason or None,
            )
            if marked is None:
                return None
            sim_time = await connection.fetchval(
                "SELECT date FROM messages WHERE id = $1", message_id
            )
            ordered = sorted(actions, key=lambda a: a.case_id or 0)
            for action in ordered:
                case_id = await self.apply_action(
                    connection, message_id, sim_time, action
                )
                case_ids.append(case_id)
        return case_ids

    async def record_triage_failure(self, message_id: str) -> int:
        """Count one failed triage attempt on an untriaged email; returns the new count."""
        return await self.pool.fetchval(
            "UPDATE messages SET triage_attempts = triage_attempts + 1 "
            "WHERE id = $1 RETURNING triage_attempts",
            message_id,
        )

    async def suspicion(self, message_id: str) -> tuple[bool, str | None]:
        """Whether triage flagged the message as suspicious, and why (D19)."""
        row = await self.pool.fetchrow(
            "SELECT suspicious, risk_reason FROM messages WHERE id = $1", message_id
        )
        return (row["suspicious"], row["risk_reason"]) if row else (False, None)

    async def triage_note(self, message_id: str) -> str | None:
        """The remark triage left on a message, if any."""
        return await self.pool.fetchval(
            "SELECT triage_note FROM messages WHERE id = $1", message_id
        )

    async def apply_action(
        self,
        connection: asyncpg.Connection,
        message_id: str,
        sim_time: datetime,
        action: CaseAction,
    ) -> int:
        """One `CaseAction` inside `apply_triage`'s transaction; returns the case id."""
        data = {"message_id": message_id, **action.data}
        if action.kind == "note":
            assert action.case_id is not None, "a note needs a case"
            await connection.execute(
                "INSERT INTO events (case_id, kind, text, data, sim_time) "
                "VALUES ($1, 'note', $2, $3, $4)",
                action.case_id,
                action.text,
                data,
                sim_time,
            )
            return action.case_id
        case_id = action.case_id
        if case_id is None:
            case_id = await connection.fetchval(
                "INSERT INTO cases (title, urgency, summary, property_id) "
                "VALUES ($1, $2, $3, $4) RETURNING id",
                action.title,
                action.urgency,
                action.summary,
                action.property_id,
            )
        else:
            await self.raise_urgency_and_reopen(connection, case_id, action.urgency)
        await connection.execute(
            "INSERT INTO case_messages (case_id, message_id, excerpt) VALUES ($1, $2, $3) "
            "ON CONFLICT DO NOTHING",
            case_id,
            message_id,
            action.summary,
        )
        if action.party is not None:
            await connection.execute(
                "INSERT INTO case_parties (case_id, email, role, name) VALUES ($1, $2, $3, $4) "
                "ON CONFLICT DO NOTHING",
                case_id,
                action.party.email,
                action.party.role,
                action.party.name,
            )
        await connection.execute(
            "INSERT INTO events (case_id, kind, text, data, sim_time) "
            "VALUES ($1, 'email', $2, $3, $4)",
            case_id,
            action.text,
            data,
            sim_time,
        )
        if action.operator_reason is not None:
            await self.hand_to_operator(
                connection, case_id, action.operator_reason, sim_time
            )
        await self.write_deadline(connection, case_id)
        return case_id

    async def raise_urgency_and_reopen(
        self, connection: asyncpg.Connection, case_id: int, urgency: str
    ) -> None:
        """Urgency goes up, never down; a closed case reopens, a waiting one is open again.

        `needs_operator` and `manual` stay as they are: a person owns those.
        """
        row = await connection.fetchrow(
            "SELECT urgency, status FROM cases WHERE id = $1 FOR UPDATE", case_id
        )
        if row is None:
            raise LookupError(f"case {case_id} does not exist")
        reopened = row["status"] in ("closed", "waiting")
        status = "open" if reopened else row["status"]
        await connection.execute(
            "UPDATE cases SET urgency = $2, status = $3, updated_at = now(), "
            "waiting_for = CASE WHEN $4 THEN NULL ELSE waiting_for END WHERE id = $1",
            case_id,
            more_urgent(row["urgency"], urgency).value,
            status,
            reopened,
        )

    async def hand_to_operator(
        self,
        connection: asyncpg.Connection,
        case_id: int,
        reason: str,
        sim_time: datetime,
    ) -> None:
        """Stop the case for a person with a reason (not for a case the operator took over)."""
        await connection.execute(
            "UPDATE cases SET status = 'needs_operator', waiting_for = $2, updated_at = now() "
            "WHERE id = $1 AND status <> 'manual'",
            case_id,
            reason,
        )
        await connection.execute(
            "INSERT INTO events (case_id, kind, text, sim_time) VALUES ($1, 'handover', $2, $3)",
            case_id,
            reason,
            sim_time,
        )

    async def write_deadline(
        self, connection: asyncpg.Connection, case_id: int
    ) -> None:
        """Recompute `cases.deadline` from the case's mail (the mail is the truth, the column a cache)."""
        urgency = await connection.fetchval(
            "SELECT urgency FROM cases WHERE id = $1", case_id
        )
        rows = await connection.fetch(
            "SELECT m.direction, m.date, m.body FROM case_messages cm "
            "JOIN messages m ON m.id = cm.message_id WHERE cm.case_id = $1",
            case_id,
        )
        mails = [mail_of(row) for row in rows]
        await connection.execute(
            "UPDATE cases SET deadline = $2 WHERE id = $1",
            case_id,
            case_deadline(mails, urgency),
        )

    async def refresh_deadline(self, case_id: int) -> None:
        """Recompute a case's deadline; call when its mail changes (a reply was sent)."""
        async with self.pool.acquire() as connection:
            await self.write_deadline(connection, case_id)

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
