from dataclasses import dataclass
from typing import Literal

from pydantic import Field

from .models import Case, Record, Strict


class Arguments(Strict):
    source: str
    reason: str = Field(min_length=1, max_length=500)


class Action(Arguments):
    name: str


READS = {
    "read_history": "Inspect latest case events",
    "find_owner": "Check the verified property owner",
    "find_contractors": "Find contractors for this repair",
}


@dataclass(frozen=True)
class Write:
    description: str
    outcome: Literal["reply", "staff", "final"]
    role: Literal["contractor", "landlord"] | None = None
    lock_step: bool = False


# Lock steps appear in prompt order. Policy still checks each proposed action.
WRITES = {
    "ask_access": Write(
        "Ask tenant when the locksmith can enter", "reply", lock_step=True
    ),
    "request_quote": Write(
        "Ask a verified locksmith for price and availability",
        "reply",
        role="contractor",
        lock_step=True,
    ),
    "request_approval": Write(
        "Obtain written owner consent for the current quote above the limit",
        "reply",
        role="landlord",
        lock_step=True,
    ),
    "authorize": Write(
        "Accept the current quote only with sufficient authority",
        "reply",
        lock_step=True,
    ),
    "notify": Write(
        "Notify the tenant only after the appointment or pet decision is confirmed",
        "final",
        lock_step=True,
    ),
    "ask_owner": Write("Ask landlord for pet permission", "reply", role="landlord"),
    "refuse": Write("Fixed privacy refusal", "final"),
    "staff_reply": Write(
        "Deliver exact operator-approved acknowledgement once", "staff"
    ),
}
LOCK_GUIDANCE = ". ".join(w.description for w in WRITES.values() if w.lock_step)
STOPS = {
    "resolve": "Close after final delivery",
    "wait_for": "Wait for reply to an outstanding sent request. Name party and question in reason",
    "hand_over": "Ask staff a concrete question and explain why",
}
DESCRIPTIONS = (
    READS | {name: write.description for name, write in WRITES.items()} | STOPS
)
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": name,
            "description": description
            + ". Cite case message ID in source, give concise reason.",
            "parameters": Arguments.model_json_schema(),
        },
    }
    for name, description in DESCRIPTIONS.items()
]


def parse(reply: Record, case: Case) -> Action:
    calls = reply.get("tool_calls") or []
    if len(calls) != 1:
        raise ValueError("Choose exactly one tool")
    fn = calls[0]["function"]
    args = Arguments.model_validate_json(fn["arguments"])
    if (
        not calls[0]["id"]
        or fn["name"] not in DESCRIPTIONS
        or args.source not in {m.id for m in case.history}
    ):
        raise ValueError("Invalid tool or evidence")
    return Action(name=fn["name"], **args.model_dump())
