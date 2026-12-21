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
WRITES = {
    "ask_access": "Ask tenant when the locksmith can enter",
    "request_quote": "Ask a verified locksmith for price and availability",
    "request_approval": "Ask owner to approve latest written locksmith quote",
    "authorize": "Accept current quote only with sufficient authority",
    "notify": "Tell tenant confirmed slot or owner's pet decision",
    "ask_owner": "Ask landlord for pet permission",
    "refuse": "Fixed privacy refusal",
    "staff_reply": "Deliver exact operator-approved acknowledgement once",
}
STOPS = {
    "resolve": "Close after final delivery",
    "wait_for": "Wait for reply to an outstanding sent request. Name party and question in reason",
    "hand_over": "Ask staff a concrete question and explain why",
}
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
    for name, description in (READS | WRITES | STOPS).items()
]


def parse(reply: Record, case: Case) -> Action:
    calls = reply.get("tool_calls") or []
    if len(calls) != 1:
        raise ValueError("Choose exactly one tool")
    fn = calls[0]["function"]
    args = Arguments.model_validate_json(fn["arguments"])
    if (
        not calls[0]["id"]
        or fn["name"] not in READS | WRITES | STOPS
        or args.source not in {m.id for m in case.history}
    ):
        raise ValueError("Invalid tool or evidence")
    return Action(name=fn["name"], **args.model_dump())
