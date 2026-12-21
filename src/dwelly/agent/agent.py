import asyncio
import json
import logging
from collections.abc import Callable
from typing import Protocol

from dwelly.agent.prompts import CASE_PROMPT
from dwelly.agent.schemas import Action
from dwelly.agent.tools import READS, TOOLS, parse
from dwelly.domain.models import Case, Record
from dwelly.domain.policy import HOURS

log = logging.getLogger(__name__)


class Gateway(Protocol):
    async def chat(self, stage: str, payload: Record, case_id: int) -> Record: ...
    async def contacts(self, **params: str) -> list[Record]: ...


class CaseAgent:
    def __init__(self, api: Gateway) -> None:
        self.api = api

    async def observe(self, case: Case, name: str) -> Record:
        if name == "read_history":
            return {"events": [m.model_dump(mode="json") for m in case.history]}
        if name == "find_owner":
            rows = await self.api.contacts(role="landlord")
            return {
                "owners": [
                    r["email"]
                    for r in rows
                    if any(p["id"] == case.property_id for p in r["properties"])
                ]
            }
        return {
            "contractors": [
                (r["email"], r["trades"])
                for r in await self.api.contacts(role="contractor")
            ]
        }

    async def run(
        self, case: Case, current: Callable[[], bool] | None = None
    ) -> Action:
        if case.instruction:
            return Action(
                name="staff_reply",
                source=case.history[0].id,
                reason="Deliver the exact acknowledgement approved at this revision",
            )
        messages = [
            {"role": "system", "content": CASE_PROMPT + f" Reply hours {HOURS}."},
            {"role": "user", "content": case.model_dump_json()},
        ]
        seen = set()
        async with asyncio.timeout(110):
            for turn in range(6):
                if current and not current():
                    raise ValueError("Case changed")
                reply = await self.api.chat(
                    "case",
                    {
                        "messages": messages,
                        "tools": TOOLS,
                        "parallel_tool_calls": False,
                    },
                    case.id,
                )
                if current and not current():
                    raise ValueError("Case changed")
                try:
                    action = parse(reply, case)
                except ValueError, TypeError, KeyError, IndexError:
                    if turn:
                        raise ValueError("Invalid tool response") from None
                    messages.append(
                        {
                            "role": "user",
                            "content": "Choose exactly one listed function and a valid source ID.",
                        }
                    )
                    continue
                log.info(
                    "Case %s rev %s tool %s evidence %s",
                    case.id,
                    case.revision,
                    action.name,
                    action.source,
                )
                if action.name not in READS:
                    return action
                if action.name in seen:
                    raise ValueError("Repeated read")
                seen.add(action.name)
                result = await self.observe(case, action.name)
                messages.extend(
                    [
                        reply,
                        {
                            "role": "tool",
                            "tool_call_id": reply["tool_calls"][0]["id"],
                            "content": json.dumps(result),
                        },
                    ]
                )
        raise ValueError("Turn limit")
