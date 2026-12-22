"""Pure helpers of the cabinet: ordering, plain-word texts, event and feed rows, model cost.

No Streamlit and no database here, so unit tests import it freely. `queries` builds the rows
with these helpers and `app` lays them out. "Now" on the case pages is always the simulated time
(`Store.sim_now`), never the wall clock; the live feed is ordered by when rows were written.
Text that came from emails or models is untrusted: `app` shows it with `st.text`, or through
`md` (every markdown character escaped) when it sits inside styled markdown.
"""

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from dwelly.policy import REPLY_HOURS, Urgency
from dwelly.store.store import URGENCIES

# label and badge colour (`st.badge` colours) per urgency
URGENCY_BADGES = {
    "emergency": ("Emergency", "red"),
    "urgent": ("Urgent", "orange"),
    "routine": ("Routine", "gray"),
}
PURPOSE_LABELS = {
    "triage": "Triage",
    "case_agent": "Case agent",
    "contractor_judge": "Go-ahead check",
}
# Feed filters: group → label.
FEED_GROUPS = {
    "mail": "Mail",
    "triage": "Triage",
    "agent": "Agent",
    "model": "Model calls",
    "tool": "Tools",
    "operator": "Operator",
}
OPERATOR_KINDS = {
    "operator_decision",
    "take_over",
    "operator_closed",
    "not_suspicious",
}
# Events the conversation already shows as the email itself.
HIDDEN_KINDS = {"email", "send_started", "sent"}
DECISION_TITLES = {
    "approve": "Operator approved the spend",
    "decline": "Operator declined the spend",
    "send_text": "Operator sent a reply",
    "instruction": "Operator instructed the agent",
    "close": "Operator closed the case",
}
# kind → (icon, title); the icons are Streamlit's Material shortcodes
EVENT_LOOK = {
    "quote": (":material/request_quote:", "Quote recorded"),
    "approval": (":material/thumb_up:", "Landlord approved"),
    "authorised": (":material/handyman:", "Work authorised"),
    "wait": (":material/hourglass_top:", "Waiting for a reply"),
    "no_reply": (":material/notifications_paused:", "No reply yet"),
    "handover": (":material/front_hand:", "Handed to a person"),
    "take_over": (":material/person:", "Operator took the case over"),
    "operator_closed": (":material/task_alt:", "Operator closed the case"),
    "not_suspicious": (":material/verified_user:", "Marked not suspicious"),
    "send_failed": (":material/error:", "An email could not be sent"),
    "close": (":material/task_alt:", "Case closed"),
    "note": (":material/sticky_note_2:", "Note"),
}
MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|<>~:$=&\"'^@])")
# snake_case words (tool names, topic codes) outside e-mail addresses
SNAKE = re.compile(r"(?<![\w@.])([a-z][a-z0-9]*(?:_[a-z0-9]+)+)(?![\w@])")
# message and thread ids the agent quotes in its own words ("(msg_rl2gx929)")
QUOTED_ID = re.compile(r"\s*\((?:email |thread )?(?:msg|thr)_[A-Za-z0-9]+\)")
BARE_ID = re.compile(r"\b(?:msg|thr)_[A-Za-z0-9]+\b")
# triage's hand-over prefixes and their plain wording (`re.sub` templates)
PREFIXES = [
    (re.compile(r"Hand-over topic ([a-z_]+): "), r"a \1 always goes to a person: "),
    (re.compile(r"^suspicious: "), "Looks suspicious: "),
]


@dataclass(frozen=True)
class CaseCard:
    """One case as the list shows it. Times are sim times; `last_activity` is its latest event."""

    id: int
    title: str
    urgency: str
    status: str
    summary: str
    deadline: datetime | None
    waiting_for: str | None
    last_activity: datetime | None
    quote_amount: float | None  # the latest quote, only while no approval came after it
    author: str | None = None  # who wrote the first email (name, else address)
    waiting_party: str | None = None  # the address `wait_for` waits on
    waiting_name: str | None = None  # that party's name when known
    waiting_since: datetime | None = None
    handed_at: datetime | None = None  # the latest hand-over to a person
    property_id: str | None = None
    running: bool = False  # an agent run holds the case right now


@dataclass(frozen=True)
class UsageRow:
    """Model calls summed for one model and purpose, with the estimated cost in USD."""

    model: str
    purpose: str
    calls: int
    prompt_tokens: int
    completion_tokens: int
    cost: float


@dataclass(frozen=True)
class EventView:
    """How an event looks: a Material icon, a short title and an untrusted detail line."""

    icon: str
    title: str
    detail: str


@dataclass(frozen=True)
class MailText:
    """An email as the live feed expands it: `key` is the message id (the page remembers what is open)."""

    key: str
    sender: str
    recipients: str
    subject: str
    text: str


@dataclass(frozen=True)
class FeedRow:
    """One line of the live feed. `at` is the real time the row was written; `call_id` is the
    `model_calls.id` of a model-call row (the page opens its full prompt and response)."""

    at: datetime
    case_id: int | None
    group: str
    icon: str
    title: str
    detail: str
    call_id: int | None = None
    mail: MailText | None = None  # set on email rows: the arrow opens it


@dataclass(frozen=True)
class LiveStrip:
    """The "now" strip of the live page."""

    sim_now: datetime | None
    untriaged: int  # inbound mail waiting for triage
    queued: int  # cases that need a run and are free
    running: list[int]  # cases an agent run holds now
    cost: dict[str, float]  # estimated USD per purpose
    overdue: int = 0  # cases whose reply deadline has passed (sim time)


# --- plain words ---------------------------------------------------------------------------------


def md(text: str) -> str:
    """Untrusted text made safe for `st.markdown`: every markdown character escaped, one line."""
    return MD_SPECIAL.sub(r"\\\1", " ".join(text.split()))


def humanize(text: str, addresses: Mapping[str, str] | None = None) -> str:
    """Codes in plain words: message ids dropped, known property ids → addresses,
    `snake_case` words → spaced words."""
    text = BARE_ID.sub("an email", QUOTED_ID.sub("", text))
    for property_id, address in (addresses or {}).items():
        text = text.replace(property_id, address)
    return SNAKE.sub(lambda m: m.group(1).replace("_", " "), text)


def plain_reason(text: str, addresses: Mapping[str, str] | None = None) -> str:
    """A hand-over reason as the operator reads it (triage's prefixes and codes rewritten)."""
    for pattern, template in PREFIXES:
        text = pattern.sub(template, text)
    text = humanize(text, addresses)
    return text[:1].upper() + text[1:]


def property_text(property_id: str | None, addresses: Mapping[str, str]) -> str | None:
    """The address of the case's property; the id with a remark when the address is unknown."""
    if property_id is None:
        return None
    address = addresses.get(property_id)
    return address or f"{humanize(property_id)} (address not recorded yet)"


def first_name(name: str | None, email: str | None) -> str:
    """A person as the operator calls them: the name, else the address."""
    return name or email or "someone"


# --- times -----------------------------------------------------------------------------------------


def minutes_between(now: datetime, then: datetime) -> int:
    """Whole minutes from `then` to `now`, never negative (the sim clock may restart)."""
    return max(0, int((now - then).total_seconds() // 60))


def format_minutes(minutes: int) -> str:
    """`35 min`, `1 h`, `2 h 5 min`."""
    hours, rest = divmod(minutes, 60)
    if hours == 0:
        return f"{rest} min"
    return f"{hours} h" if rest == 0 else f"{hours} h {rest} min"


def ago_text(now: datetime | None, then: datetime | None) -> str:
    """`N min ago`, or an empty string when either time is unknown."""
    if now is None or then is None:
        return ""
    return f"{format_minutes(minutes_between(now, then))} ago"


def since_text(now: datetime | None, then: datetime | None) -> str:
    """`, 35 min` for a known span, else an empty string (for the end of a state line)."""
    if now is None or then is None:
        return ""
    return f", {format_minutes(minutes_between(now, then))}"


# --- the case list ---------------------------------------------------------------------------------


def order_cards(
    cards: Iterable[CaseCard], now: datetime | None = None
) -> list[CaseCard]:
    """Needs a person first, overdue cases first within a group, then urgency, then the nearest deadline; closed last."""

    def key(card: CaseCard) -> tuple[int, int, int, int, int, float, int]:
        return (
            int(card.status == "closed"),
            int(card.status != "needs_operator"),
            int(not is_overdue(card, now)),
            URGENCIES.index(card.urgency),
            int(card.deadline is None),
            card.deadline.timestamp() if card.deadline else 0.0,
            card.id,
        )

    return sorted(cards, key=key)


def waiting_what(card: CaseCard) -> str:
    """What the agent waits for, without the party's address `wait_for` puts in front."""
    text = card.waiting_for or ""
    if card.waiting_party and text.lower().startswith(card.waiting_party.lower() + ":"):
        text = text[len(card.waiting_party) + 1 :].strip()
    return text


def state_text(card: CaseCard, now: datetime | None) -> str:
    """The case's state in one plain line: who has it, what it waits for, for how long.

    E.g. `Approval of £290 — waiting for Peter, 35 min`, `Needs a person, 20 min`,
    `With a person, 5 min` (an emergency: a person owns it from the start, so no "overdue").
    """
    if card.status == "needs_operator":
        prefix = "With a person" if card.urgency == "emergency" else "Needs a person"
        return prefix + since_text(now, card.handed_at or card.last_activity)
    if card.status == "manual":
        return "Taken over by a person"
    if card.status == "closed":
        return "Closed"
    if card.running:
        return "The agent is working on it now"
    if card.status == "waiting":
        who = card.waiting_name or card.waiting_party or humanize(waiting_what(card))
        span = since_text(now, card.waiting_since or card.last_activity)
        if card.quote_amount is not None:  # a quote with no approval after it
            return f"Approval of £{card.quote_amount:g} — waiting for {who}{span}"
        return f"Waiting for {who}{span}"
    return "Queued for the agent"


def deadline_counts(card: CaseCard, now: datetime | None) -> bool:
    """Whether the card's deadline is worth showing: the reply is the agency's to give.

    False without a deadline or clock, for closed and taken-over cases, and for an emergency
    with a person (its clock starts at once, so "overdue" would only be noise).
    """
    if card.deadline is None or now is None or card.status in ("closed", "manual"):
        return False
    return not (card.urgency == "emergency" and card.status == "needs_operator")


def is_overdue(card: CaseCard, now: datetime | None) -> bool:
    """The reply deadline is before the simulated "now" (the deadline is cleared once the agency replies)."""
    return (
        deadline_counts(card, now)
        and card.deadline is not None
        and now is not None
        and card.deadline < now
    )


def deadline_text(card: CaseCard, now: datetime | None) -> str | None:
    """`due in 1 h 10 min` or `overdue by 20 min` while the reply is the agency's to give."""
    if not deadline_counts(card, now) or card.deadline is None or now is None:
        return None
    if card.deadline >= now:
        return f"due in {format_minutes(minutes_between(card.deadline, now))}"
    return f"overdue by {format_minutes(minutes_between(now, card.deadline))}"


def deadline_badge(card: CaseCard, now: datetime | None) -> tuple[str, str] | None:
    """(label, colour) of the list's deadline badge: red overdue, orange under an hour, else grey."""
    if not deadline_counts(card, now) or card.deadline is None or now is None:
        return None
    if is_overdue(card, now):
        return (
            f"⏰ overdue {format_minutes(minutes_between(now, card.deadline))}",
            "red",
        )
    left = minutes_between(card.deadline, now)
    return f"due in {format_minutes(left)}", "orange" if left < 60 else "gray"


def overdue_banner(card: CaseCard, now: datetime | None) -> str | None:
    """`Aisha waits since 09:02, the reply was due at 13:02`, for an overdue case; None otherwise.

    The waiting start is the deadline minus the reply hours of the case's urgency (the deadline
    is the oldest unanswered email plus those hours), so it is exact unless the urgency rose later.
    """
    if not is_overdue(card, now) or card.deadline is None:
        return None
    since = card.deadline - timedelta(hours=REPLY_HOURS[Urgency(card.urgency)])
    who = card.author or "The sender"
    return (
        f"{who} waits since {since:%H:%M}: the reply was due at {card.deadline:%H:%M}"
    )


def stop_reason(card: CaseCard, addresses: Mapping[str, str]) -> str | None:
    """Why the agent stopped, in plain words, for a case that needs a person."""
    if card.status != "needs_operator":
        return None
    if not card.waiting_for:
        return "No reason was recorded."
    return plain_reason(card.waiting_for, addresses)


# --- events ----------------------------------------------------------------------------------------


def event_group(kind: str) -> str:
    """The feed filter an event belongs to."""
    if kind in OPERATOR_KINDS:
        return "operator"
    if kind == "tool":
        return "tool"
    if kind == "email":
        return "triage"
    return "agent"


def tool_view(text: str, data: Mapping[str, Any]) -> EventView:
    """A `tool` event: what the agent did, or what was refused and why."""
    name = humanize(str(data.get("tool", "a tool")))
    args = str(data.get("args", ""))
    if data.get("ok", True):
        return EventView(":material/check_circle:", f"Agent used {name}", args)
    return EventView(":material/block:", f"Refused: {name}", text or args)


def event_view(
    kind: str,
    text: str,
    data: Mapping[str, Any],
    addresses: Mapping[str, str] | None = None,
) -> EventView | None:
    """How an agent or operator event looks; None for those the conversation shows as email."""
    if kind in HIDDEN_KINDS:
        return None
    if kind == "tool":
        return tool_view(text, data)
    if kind == "operator_decision":
        decision = str(data.get("kind", ""))
        title = DECISION_TITLES.get(decision, "Operator decision")
        if decision == "send_text" and data.get("to"):
            title += f" to {data['to']}"
        return EventView(":material/person:", title, text)
    if kind == "handover":
        return EventView(*EVENT_LOOK[kind], plain_reason(text, addresses))
    icon, title = EVENT_LOOK.get(kind, (":material/info:", humanize(kind).capitalize()))
    return EventView(icon, title, humanize(text, addresses))


# --- model calls -----------------------------------------------------------------------------------


def reply_message(response: Mapping[str, Any]) -> Mapping[str, Any]:
    """The assistant message of a stored chat-completion response (empty when missing)."""
    choices = response.get("choices") or [{}]
    return choices[0].get("message") or {}


def chosen_tools(response: Mapping[str, Any]) -> list[str]:
    """The tool names a case-agent reply called, in order."""
    calls = reply_message(response).get("tool_calls") or []
    return [str(c.get("function", {}).get("name", "?")) for c in calls]


def reply_json(response: Mapping[str, Any]) -> dict[str, Any]:
    """The JSON object a structured reply (triage, judge) carried; empty when it has none."""
    try:
        parsed = json.loads(reply_message(response).get("content") or "")
    except json.JSONDecodeError, TypeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def triage_title(answer: Mapping[str, Any]) -> str:
    """What triage decided about one email, in a few words."""
    if answer.get("auto_reply"):
        return "Triage: an automatic reply"
    issues = answer.get("issues") or []
    parts = [
        f"{issue.get('title', '?')} ({issue.get('urgency', '?')}, "
        f"{humanize(str(issue.get('topic', '?')))})"
        for issue in issues
    ]
    flag = " — looks suspicious" if answer.get("suspicious") else ""
    if not parts:
        return f"Triage: no issue{flag}"
    return f"Triage: {'; '.join(parts)}{flag}"


def call_title(purpose: str, response: Mapping[str, Any], step: int | None) -> str:
    """A model call as the feed shows it: what the model decided."""
    if purpose == "case_agent":
        tools = [humanize(t) for t in chosen_tools(response)]
        start = "New agent run. " if step == 1 else ""
        chose = f"chose {', '.join(tools)}" if tools else "answered without a tool"
        return f"{start}Agent {chose}"
    if purpose == "triage":
        return triage_title(reply_json(response))
    if purpose == "contractor_judge":
        verdict = reply_json(response).get("authorises")
        if verdict is None:
            return "Go-ahead check"
        return "Go-ahead check: " + ("a go-ahead" if verdict else "not a go-ahead")
    return f"{humanize(purpose).capitalize()} model call"


def call_detail(
    prompt_tokens: int,
    completion_tokens: int,
    latency_ms: int,
    cost: float,
    error: str | None,
) -> str:
    """Tokens, time and cost of a call (and its error)."""
    detail = (
        f"{prompt_tokens:,} in / {completion_tokens:,} out · "
        f"{latency_ms / 1000:.1f} s · ${cost:.4f}"
    )
    return f"FAILED: {error} · {detail}" if error else detail


# --- the live feed ---------------------------------------------------------------------------------


def address_text(addresses: Iterable[Mapping[str, Any]]) -> str:
    """`Name <email>, ...` for the wire addresses of one header."""
    return ", ".join(
        f"{a['name']} <{a.get('email', '')}>"
        if a.get("name")
        else str(a.get("email", ""))
        for a in addresses
    )


def mail_row(
    at: datetime,
    case_id: int | None,
    direction: str,
    body: Mapping[str, Any],
    suspicious: bool,
) -> FeedRow:
    """An email in the feed: who wrote to whom, and the subject; `mail` holds the full text."""
    subject = str(body.get("subject", ""))
    sender = body.get("from") or {}
    mail = MailText(
        str(body.get("id", "")),
        address_text([sender]),
        address_text(body.get("to") or []),
        subject,
        str(body.get("text", "")),
    )
    if direction == "inbound":
        who = first_name(sender.get("name"), sender.get("email"))
        flag = " (flagged as suspicious)" if suspicious else ""
        return FeedRow(
            at,
            case_id,
            "mail",
            ":material/mail:",
            f"Email from {who}{flag}",
            subject,
            mail=mail,
        )
    names = [first_name(a.get("name"), a.get("email")) for a in body.get("to") or []]
    return FeedRow(
        at,
        case_id,
        "mail",
        ":material/send:",
        f"Agency emailed {', '.join(names) or 'someone'}",
        subject,
        mail=mail,
    )


def event_row(
    at: datetime,
    case_id: int,
    kind: str,
    text: str,
    data: Mapping[str, Any],
    addresses: Mapping[str, str] | None = None,
) -> FeedRow | None:
    """An event in the feed; None for those the mail rows already show (sends)."""
    if kind == "email":
        topic = humanize(str(data.get("topic", ""))) or "no topic"
        return FeedRow(
            at,
            case_id,
            "triage",
            ":material/move_to_inbox:",
            f"Email sorted into the case ({topic})",
            humanize(text, addresses),
        )
    view = event_view(kind, text, data, addresses)
    if view is None:
        return None
    return FeedRow(at, case_id, event_group(kind), view.icon, view.title, view.detail)


def merge_feed(
    rows: Iterable[FeedRow],
    groups: Iterable[str] | None = None,
    case_id: int | None = None,
    limit: int = 80,
) -> list[FeedRow]:
    """Newest first, only the chosen groups and case, at most `limit` rows."""
    wanted = set(groups) if groups is not None else set(FEED_GROUPS)
    kept = [
        row
        for row in rows
        if row.group in wanted and (case_id is None or row.case_id == case_id)
    ]
    return sorted(kept, key=lambda row: row.at, reverse=True)[:limit]
