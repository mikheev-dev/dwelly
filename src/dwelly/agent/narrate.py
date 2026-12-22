"""The case agent's log lines in plain words: why a run starts, one model call, a tool's outcome.

Pure helpers used by `CaseAgent` (`loop`); the line layout itself is `core.log.ReadableFormatter`.
"""

from collections import Counter
from typing import Any

from dwelly.agent.tools import ToolResult
from dwelly.core.log import short_count, short_model, shorten
from dwelly.mock.model_proxy import call_cost
from dwelly.model.client import CallRecord
from dwelly.store.records import CaseMail, Party, StoredEvent

# run-event kind -> words for "why the run starts"
REASONS = {
    "email": "new email",
    "decision": "decision",
    "operator_decision": "operator decision",
    "no_reply": "no reply",
}


def run_reason(events: list[StoredEvent]) -> str:
    """Why a run starts: the run-events after the last tool call of an earlier run, counted.

    An approximation (the claim's `handled_upto` is not in the snapshot), good enough for a log line.
    """
    last_tool = max((i for i, e in enumerate(events) if e.kind == "tool"), default=-1)
    counts = Counter(e.kind for e in events[last_tool + 1 :] if e.kind in REASONS)
    if not counts:
        return "another look"
    return ", ".join(f"{n} {REASONS[kind]}" for kind, n in counts.items())


def news_line(mail: list[CaseMail], parties: list[Party]) -> str | None:
    """ "read new mail from Keyline Locksmiths": logged when a run picks the mail up (not when triage filed it)."""
    if not mail:
        return None
    senders = dict.fromkeys(party_name(parties, m.message.from_.email) for m in mail)
    return f"read new mail from {', '.join(senders)}"


def model_line(record: CallRecord, tools: list[str]) -> str:
    """`sonnet · 4.3k→49 tok · 0.8 s · $0.013 → list_contractors`."""
    cost = call_cost(record.model, record.prompt_tokens, record.completion_tokens)
    chosen = ", ".join(tools) or "text, no tool"
    return (
        f"{short_model(record.model)} · {short_count(record.prompt_tokens)}→"
        f"{short_count(record.completion_tokens)} tok · {record.latency_ms / 1000:.1f} s · "
        f"${cost:.3f} → {chosen}"
    )


def party_name(parties: list[Party], email: str) -> str:
    """A party's name when the case knows it, else the address."""
    return next((p.name for p in parties if p.email == email and p.name), email)


def tool_line(
    name: str, args: Any, result: ToolResult, parties: list[Party]
) -> tuple[str, str] | None:
    """(kind, text) of a tool outcome worth an INFO line, None for the rest (lookups, refusals the gate made).

    A send is logged by `Outbox`, a guard refusal by `Toolbox`, a hand-over by `Store.hand_over`.
    """
    if not result.ok:
        return None
    if name == "wait_for":
        who = party_name(parties, getattr(args, "party", ""))
        return "wait", f"for {who}: {shorten(getattr(args, 'what', ''))}"
    if name == "close":
        return "closed", shorten(getattr(args, "summary", ""), 80)
    return None
