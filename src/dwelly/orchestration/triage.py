import json
import logging
import re
from dataclasses import dataclass

from dwelly.agent.agent import Gateway
from dwelly.agent.prompts import TRIAGE_PROMPT
from dwelly.agent.schemas import Issue, Routing
from dwelly.diagnostics import failure_location
from dwelly.domain.models import Case, Entry, Record
from dwelly.domain.policy import HANDOVER, RANK, deadline, urgency
from dwelly.infrastructure.schemas import Message
from dwelly.infrastructure.store import Store

log = logging.getLogger(__name__)


AUTO = re.compile(r"^(automatic reply|out of office|auto.?reply)", re.IGNORECASE)


def candidates(cases: list[Case], mail: Message, contact: Record) -> list[Case]:
    properties = {p["id"] for p in contact.get("properties", [])}

    def direct(c: Case) -> bool:
        return any(
            m.thread == mail.thread_id or m.id == mail.in_reply_to for m in c.history
        )

    return sorted(
        [
            c
            for c in cases
            if direct(c)
            or c.property_id in properties
            or any(m.email == mail.sender.email for m in c.history)
        ],
        key=lambda c: not direct(c),
    )


def attach(c: Case, m: Message, issue: Issue, role: str) -> None:
    c.history.append(
        Entry(
            id=m.id,
            email=m.sender.email,
            thread=m.thread_id,
            date=m.date,
            text=m.text if role in ("landlord", "contractor") else issue.excerpt,
            role=role,
            parent=m.in_reply_to,
        )
    )
    c.turns = 0
    c.instruction = ""
    text = m.subject + " " + m.text
    priority = urgency(text, m.date, issue.urgency)
    c.urgency = min((priority, c.urgency), key=RANK.index)
    if role == "tenant" or not c.history[:-1]:
        c.unanswered_since = min(c.unanswered_since or m.date, m.date)
    if c.unanswered_since:
        c.deadline = deadline(c.unanswered_since, c.urgency)
    if c.status != "needs_operator":
        c.resume()
    if priority == "emergency" or HANDOVER.search(text) or issue.review:
        c.pause(
            f"{priority} · {issue.topic}. Review the evidence and decide the next response."
        )


@dataclass(frozen=True)
class Match:
    case: Case | None
    review: bool
    neighbours: list[Case]


def match_issue(
    issue: Issue, choices: list[Case], contact: Record, prop: Record, mail: Message
) -> Match:
    """Check proposed links without mutating the model output or case snapshots."""
    match = (
        next((c for c in choices if c.id == issue.case_id), None)
        if issue.case_id
        else None
    )
    if match and prop and match.property_id and match.property_id != prop["id"]:
        match = None
    if match and not contact and mail.sender.email != match.history[0].email:
        match = None
    if not match:
        same = [c for c in choices if c.topic == issue.topic and c.status != "closed"]
        return Match(None, issue.review or bool(issue.case_id) or bool(same), same)
    new_contractor_thread = contact.get("role") == "contractor" and not any(
        h.email == mail.sender.email and h.thread == mail.thread_id
        for h in match.history
    )
    return Match(match, issue.review or new_contractor_thread, [])


def new_case(topic: str, prop: Record) -> Case:
    limit = prop.get("approval_limit", {})
    return Case(
        topic=topic,
        property_id=prop.get("id", ""),
        address=prop.get("address", ""),
        limit=str(limit["amount"]) if limit.get("currency") == "GBP" else "",
    )


class TriageService:
    """Route each message once, rechecking candidate revisions after model calls."""

    def __init__(self, store: Store, api: Gateway) -> None:
        self.store = store
        self.api = api

    async def classify(self, m: Message, choices: list[Case]) -> Routing:
        summaries = [
            {
                "id": c.id,
                "topic": c.topic,
                "property": c.address,
                "status": c.status,
                "thread_match": any(h.thread == m.thread_id for h in c.history),
                "last": c.history[-1].text[:300],
            }
            for c in choices[:12]
        ]
        reply = await self.api.chat(
            "triage",
            {
                "messages": [
                    {"role": "system", "content": TRIAGE_PROMPT},
                    {
                        "role": "user",
                        "content": json.dumps(
                            {
                                "mail": m.model_dump(mode="json", by_alias=True),
                                "candidates": summaries,
                            }
                        ),
                    },
                ],
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "routing",
                        "strict": True,
                        "schema": Routing.model_json_schema(),
                    },
                },
            },
            0,
        )
        result = Routing.model_validate_json(reply["content"])
        if (
            not result.issues
            or len(result.issues) > 5
            or any(
                not i.excerpt.strip() or i.excerpt not in m.text or not i.topic.strip()
                for i in result.issues
            )
        ):
            raise ValueError("Invalid issue evidence")
        return result

    def apply(
        self, m: Message, contact: Record, result: Routing, error: str = ""
    ) -> None:
        props = contact.get("properties", [])
        prop = props[0] if len(props) == 1 else {}
        with self.store.db:
            if not self.store.claim(m.id):
                return
            for issue in result.issues:
                choices = candidates(self.store.cases(), m, contact)
                match = match_issue(issue, choices, contact, prop, m)
                for possible in choices if error else match.neighbours:
                    possible.pause(f"Check possible link to {m.id} before resuming")
                    self.store.save(possible)
                c = match.case or new_case(issue.topic, prop)
                if any(h.id == m.id for h in c.history):
                    continue
                attach(
                    c,
                    m,
                    issue.model_copy(update={"review": match.review}),
                    contact.get("role", "unknown"),
                )
                self.store.order_history(c)
                if error:
                    c.pause(error)
                self.store.save(c)
                self.store.event(c.id, "inbound", m.id)

    async def route(self, m: Message) -> None:
        if AUTO.search(m.subject) or AUTO.search(m.text):
            with self.store.db:
                if self.store.claim(m.id):
                    self.store.event(0, "automatic reply", m.id)
            return
        contact = {}
        try:
            rows = await self.api.contacts(email=m.sender.email)
            if len(rows) > 1:
                raise ValueError("Ambiguous sender")
            contact = rows[0] if rows else {}
            for _attempt in range(2):
                choices = candidates(self.store.cases(), m, contact)
                result = await self.classify(m, choices)
                if [(c.id, c.revision) for c in choices] == [
                    (c.id, c.revision)
                    for c in candidates(self.store.cases(), m, contact)
                ]:
                    self.apply(m, contact, result)
                    return
            raise ValueError("Unstable case links")
        except (ValueError, TypeError, KeyError, RuntimeError, TimeoutError) as exc:
            log.warning("Triage failed for %s (%s)", m.id, failure_location(exc))
            fallback = Issue(
                topic="unassigned",
                case_id=0,
                urgency="routine",
                excerpt=m.text,
                review=True,
            )
            self.apply(
                m,
                contact,
                Routing(issues=[fallback]),
                "Triage failed · " + type(exc).__name__,
            )
